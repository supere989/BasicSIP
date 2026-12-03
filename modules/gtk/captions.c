/**
 * @file gtk/captions.c Local speech-to-text for decoded incoming audio
 *
 * The decoder copies opt-in call audio to fixed-size buffers, identified
 * by the call's audio object. A worker feeds WAV through an anonymous pipe
 * to Whisper. The GTK loop polls for text and media never waits for GTK,
 * the worker, or the recognizer.
 */

#include <re.h>
#include <rem.h>
#include <baresip.h>
#include <gtk/gtk.h>
#include <stdatomic.h>
#include <string.h>
#include "captions.h"

#define CHUNK_SECONDS 5
#define MAX_RATE 96000
#define MAX_CHANNELS 2
#define MAX_CHUNK_BYTES (CHUNK_SECONDS * MAX_RATE * MAX_CHANNELS * 4)
#define MAX_TRANSCRIPT_CHARS 16000
#define MAX_PENDING_TEXT 2048
#define MAX_ACTIVE_CAPTIONS 4
#define MAX_RECOGNIZER_OUTPUT (8 * MAX_PENDING_TEXT)

struct chunk {
	void *samples;
	size_t count;
	uint32_t rate;
	uint8_t channels;
	enum aufmt format;
};

struct caption_confidence {
	uint64_t low, medium, high;
};

struct caption_session {
	gint refs;
	/* All fields except the immutable configuration and ref count are
	 * protected by the registry lock. */
	GCancellable *cancel;
	struct chunk capture;
	struct chunk pending;
	GList pending_link;
	gint64 last_frame;
	uint64_t received, submitted, delivered, silent, invalid, dropped;
	uint64_t failures, cancelled;
	struct caption_confidence confidence;
	char text[MAX_PENDING_TEXT];
	bool active, started, failed;
};

struct caption_decoder {
	struct aufilt_dec_st base;
	const struct audio *audio;
};

struct captions_panel {
	const struct audio *audio;
	struct caption_session *session;
	GtkWidget *toggle;
	GtkWidget *transcript;
	GtkLabel *status;
	GtkTextView *view;
	guint poll;
};

static GMutex lock;
static GCond condition;
static GHashTable *sessions;
static GQueue ready = G_QUEUE_INIT;
static GThread *worker;
static char *engine;
static char *model;
static char *language;
static char *engine_libraries;
static atomic_uint_fast64_t contended;


static void session_unref(struct caption_session *session)
{
	if (!g_atomic_int_dec_and_test(&session->refs))
		return;
	if (session->started)
		info("gtk: incoming captions stopped (frames=%llu submitted=%llu "
		     "text_chunks=%llu silent=%llu invalid_frames=%llu "
		     "discarded_chunks=%llu recognizer_errors=%llu "
		     "cancelled=%llu confidence_low=%llu confidence_medium=%llu "
		     "confidence_high=%llu)\n",
		     (unsigned long long)session->received,
		     (unsigned long long)session->submitted,
		     (unsigned long long)session->delivered,
		     (unsigned long long)session->silent,
		     (unsigned long long)session->invalid,
		     (unsigned long long)session->dropped,
		     (unsigned long long)session->failures,
		     (unsigned long long)session->cancelled,
		     (unsigned long long)session->confidence.low,
		     (unsigned long long)session->confidence.medium,
		     (unsigned long long)session->confidence.high);
	g_object_unref(session->cancel);
	g_free(session->capture.samples);
	g_free(session->pending.samples);
	g_free(session);
}


static struct caption_session *session_start(const struct audio *audio)
{
	struct caption_session *session;

	if (!audio)
		return NULL;

	session = g_try_new0(struct caption_session, 1);
	if (!session)
		return NULL;
	session->capture.samples = g_try_malloc(MAX_CHUNK_BYTES);
	session->pending.samples = g_try_malloc(MAX_CHUNK_BYTES);
	session->refs = 1;
	session->cancel = g_cancellable_new();
	if (!session->capture.samples || !session->pending.samples) {
		session_unref(session);
		return NULL;
	}

	g_mutex_lock(&lock);
	if (!sessions || g_hash_table_size(sessions) >= MAX_ACTIVE_CAPTIONS ||
	    g_hash_table_contains(sessions, audio)) {
		g_mutex_unlock(&lock);
		session_unref(session);
		return NULL;
	}

	session->active = true;
	session->started = true;
	session->pending_link.data = session;
	g_hash_table_insert(sessions, (gpointer)audio, session);
	g_cond_signal(&condition);
	g_mutex_unlock(&lock);
	info("gtk: incoming captions started\n");
	return session;
}


static void session_stop(const struct audio *audio,
			 struct caption_session *session)
{
	if (!session)
		return;

	g_mutex_lock(&lock);
	if (sessions)
		g_hash_table_remove(sessions, audio);
	session->active = false;
	if (session->pending.count) {
		g_queue_unlink(&ready, &session->pending_link);
		++session->dropped;
	}
	if (session->capture.count)
		++session->dropped;
	if (session->text[0])
		++session->dropped;
	g_mutex_unlock(&lock);

	g_cancellable_cancel(session->cancel);
	session_unref(session);
}


/* Called only with the registry lock held. Replace stale work if a call is
 * producing chunks faster than the recognizer can consume them. */
static void queue_chunk(struct caption_session *session)
{
	struct chunk *capture = &session->capture;
	struct chunk *pending = &session->pending;
	void *buffer = pending->samples;

	if (pending->count) {
		++session->dropped;
	}
	else {
		g_queue_push_tail_link(&ready, &session->pending_link);
	}
	*pending = *capture;
	capture->samples = buffer;
	capture->count = 0;
	g_cond_signal(&condition);
}


static void receive_frame(struct caption_session *session,
			  const struct auframe *frame)
{
	struct chunk *chunk = &session->capture;
	const uint8_t *samples = frame->sampv;
	size_t remaining = frame->sampc;
	size_t size, target;

	++session->received;
	if (session->failed || !remaining)
		return;
	if (!samples || frame->srate < 8000 || frame->srate > MAX_RATE ||
	    !frame->ch || frame->ch > MAX_CHANNELS ||
	    remaining % frame->ch ||
	    (frame->fmt != AUFMT_S16LE && frame->fmt != AUFMT_FLOAT &&
	     frame->fmt != AUFMT_S32LE)) {
		++session->invalid;
		return;
	}

	if (chunk->count && (chunk->rate != frame->srate ||
			    chunk->channels != frame->ch ||
			    chunk->format != frame->fmt)) {
		chunk->count = 0;
		++session->dropped;
	}
	size = aufmt_sample_size(frame->fmt);
	target = CHUNK_SECONDS * frame->srate * frame->ch;
	chunk->rate = frame->srate;
	chunk->channels = frame->ch;
	chunk->format = frame->fmt;
	session->last_frame = g_get_monotonic_time();

	while (remaining) {
		size_t count = MIN(target - chunk->count, remaining);
		memcpy((uint8_t *)chunk->samples + chunk->count * size,
		       samples, count * size);
		chunk->count += count;
		if (chunk->count == target)
			queue_chunk(session);
		samples += count * size;
		remaining -= count;
	}
}


static void decoder_destructor(void *arg)
{
	struct caption_decoder *decoder = arg;
	list_unlink(&decoder->base.le);
}


static int decoder_update(struct aufilt_dec_st **state, void **ctx,
			  const struct aufilt *filter, struct aufilt_prm *prm,
			  const struct audio *audio)
{
	struct caption_decoder *decoder;
	(void)ctx;
	(void)filter;
	(void)prm;

	if (*state)
		return 0;
	decoder = mem_zalloc(sizeof(*decoder), decoder_destructor);
	if (!decoder)
		return ENOMEM;
	decoder->audio = audio;
	*state = &decoder->base;
	return 0;
}


static int decoder_frame(struct aufilt_dec_st *state, struct auframe *frame)
{
	struct caption_decoder *decoder = (struct caption_decoder *)state;
	struct caption_session *session;

	if (!g_mutex_trylock(&lock)) {
		atomic_fetch_add_explicit(&contended, 1, memory_order_relaxed);
		return 0;
	}
	session = sessions ? g_hash_table_lookup(sessions, decoder->audio) : NULL;
	if (session)
		receive_frame(session, frame);
	g_mutex_unlock(&lock);
	return 0;
}


static struct aufilt filter = {
	.name = "gtk_captions_rx",
	.decupdh = decoder_update,
	.dech = decoder_frame,
};


static void write_u16(uint8_t *at, uint16_t value)
{
	const uint16_t little = GUINT16_TO_LE(value);
	memcpy(at, &little, sizeof(little));
}


static void write_u32(uint8_t *at, uint32_t value)
{
	const uint32_t little = GUINT32_TO_LE(value);
	memcpy(at, &little, sizeof(little));
}


static GBytes *chunk_wav(const struct chunk *chunk)
{
	const uint32_t pcm_size = chunk->count * sizeof(int16_t);
	const size_t header_size = 44;
	uint8_t *wav = g_malloc(header_size + pcm_size);
	int16_t *pcm = (void *)(wav + header_size);
	uint64_t energy = 0;

	if (chunk->format == AUFMT_S16LE)
		memcpy(pcm, chunk->samples, pcm_size);
	else if (chunk->format == AUFMT_S32LE) {
		const int32_t *wide = chunk->samples;
		for (size_t i = 0; i < chunk->count; ++i)
			pcm[i] = wide[i] >> 16;
	}
	else {
		auconv_to_s16(pcm, chunk->format, chunk->samples, chunk->count);
	}
	for (size_t i = 0; i < chunk->count; ++i) {
		int32_t sample = pcm[i];
		energy += sample * sample;
		write_u16(wav + header_size + i * sizeof(*pcm), sample);
	}
	/* Avoid sending silence to the recognizer. Speech with average power
	 * below about -60 dBFS is discarded as well. */
	if (energy < chunk->count * (uint64_t)(32 * 32)) {
		g_free(wav);
		return NULL;
	}

	memcpy(wav, "RIFF", 4);
	write_u32(wav + 4, pcm_size + 36);
	memcpy(wav + 8, "WAVEfmt ", 8);
	write_u32(wav + 16, 16);
	write_u16(wav + 20, 1);
	write_u16(wav + 22, chunk->channels);
	write_u32(wav + 24, chunk->rate);
	write_u32(wav + 28, chunk->rate * chunk->channels * sizeof(int16_t));
	write_u16(wav + 32, chunk->channels * sizeof(int16_t));
	write_u16(wav + 34, 16);
	memcpy(wav + 36, "data", 4);
	write_u32(wav + 40, pcm_size);
	return g_bytes_new_take(wav, header_size + pcm_size);
}


struct recognition {
	GCancellable *cancel;
	GBytes *output;
	bool done, ok, timed_out;
};


static void recognize_done(GObject *child, GAsyncResult *result,
			   gpointer arg)
{
	struct recognition *work = arg;
	work->ok = g_subprocess_communicate_finish(G_SUBPROCESS(child), result,
						    &work->output, NULL, NULL);
	work->done = true;
}


static gboolean recognize_timeout(gpointer arg)
{
	struct recognition *work = arg;
	work->timed_out = true;
	g_cancellable_cancel(work->cancel);
	return G_SOURCE_REMOVE;
}


static int read_recognizer_output(GBytes *output, char text[MAX_PENDING_TEXT],
				  struct caption_confidence *confidence)
{
	gsize size, cursor = 0;
	const char *data = g_bytes_get_data(output, &size);

	if (size > MAX_RECOGNIZER_OUTPUT)
		return EBADMSG;
	for (gsize i = 0; i < size; ++i) {
		if (data[i] == '\033') {
			if (i + 3 >= size || data[i + 1] != '[' ||
			    data[i + 3] != 'm')
				return EBADMSG;

			/* whisper-cli --print-confidence adds one ANSI style per
			 * token. Remove it from the displayed transcript while
			 * keeping aggregate confidence counts in our log. */
			switch (data[i + 2]) {
			case '7': ++confidence->low; break;
			case '4': ++confidence->medium; break;
			case '2': ++confidence->high; break;
			case '0': break;
			default: return EBADMSG;
			}
			i += 3;
			continue;
		}
		if (data[i] == '\0' || cursor == MAX_PENDING_TEXT - 1)
			return EBADMSG;
		text[cursor++] = data[i];
	}
	text[cursor] = '\0';
	if (!g_utf8_validate(text, cursor, NULL))
		return EBADMSG;
	g_strstrip(text);
	return 0;
}


static int recognize(GMainContext *context, GCancellable *cancel, GBytes *wav,
		     char text[MAX_PENDING_TEXT],
		     struct caption_confidence *confidence)
{
	struct recognition work = {.cancel = cancel};
	const char *argv[] = {engine, "--model", model, "--language", language,
			     "--threads", "4", "--no-gpu", "--no-prints",
			     "--no-timestamps", "--print-confidence",
			     "--output-file", "/dev/null", "--file", "-", NULL};
	GSubprocessLauncher *launcher;
	GSubprocess *process;
	GSource *timeout;
	int err = 0;

	if (g_cancellable_is_cancelled(cancel))
		return ECANCELED;

	/* A non-"-" output prefix selects segment printing in whisper-cli
	 * even though the input file is stdin. With no output formats selected
	 * Whisper writes the transcript only to its stdout pipe. */
	launcher = g_subprocess_launcher_new(G_SUBPROCESS_FLAGS_STDIN_PIPE |
		G_SUBPROCESS_FLAGS_STDOUT_PIPE | G_SUBPROCESS_FLAGS_STDERR_SILENCE);
	if (engine_libraries)
		g_subprocess_launcher_setenv(launcher, "LD_LIBRARY_PATH",
					     engine_libraries, TRUE);
	process = g_subprocess_launcher_spawnv(launcher, argv, NULL);
	g_object_unref(launcher);
	if (!process)
		return EIO;

	timeout = g_timeout_source_new_seconds(20);
	g_source_set_callback(timeout, recognize_timeout, &work, NULL);
	g_source_attach(timeout, context);
	g_subprocess_communicate_async(process, wav, cancel, recognize_done,
					&work);
	while (!work.done)
		g_main_context_iteration(context, TRUE);
	g_source_destroy(timeout);
	g_source_unref(timeout);

	if (g_cancellable_is_cancelled(cancel)) {
		g_subprocess_force_exit(process);
		g_subprocess_wait(process, NULL, NULL);
		err = work.timed_out ? ETIMEDOUT : ECANCELED;
	}
	else if (!work.ok || !g_subprocess_get_successful(process)) {
		err = EIO;
	}
	else if (work.output)
		err = read_recognizer_output(work.output, text, confidence);

	g_clear_pointer(&work.output, g_bytes_unref);
	g_object_unref(process);
	return err;
}


/* Flush short final utterances when the incoming codec stops sending
 * packets instead of encoding silence. */
static void flush_idle_chunks(void)
{
	GHashTableIter iter;
	gpointer value;
	const gint64 now = g_get_monotonic_time();

	g_hash_table_iter_init(&iter, sessions);
	while (g_hash_table_iter_next(&iter, NULL, &value)) {
		struct caption_session *session = value;
		struct chunk *chunk = &session->capture;

		if (chunk->count && !session->failed &&
		    now - session->last_frame > 800 * G_TIME_SPAN_MILLISECOND) {
			if (chunk->count >= (size_t)chunk->rate * chunk->channels / 4)
				queue_chunk(session);
			else {
				chunk->count = 0;
				++session->dropped;
			}
		}
	}
}


static gpointer caption_worker(gpointer buffer)
{
	struct chunk chunk = {.samples = buffer};
	GMainContext *context = g_main_context_new();

	g_main_context_push_thread_default(context);
	g_mutex_lock(&lock);
	while (sessions) {
		struct caption_session *session;
		struct caption_confidence confidence = {0};
		GList *link;
		GBytes *wav;
		void *spare;
		char text[MAX_PENDING_TEXT] = "";
		int err = 0;
		bool report_error = false;

		flush_idle_chunks();
		link = g_queue_pop_head_link(&ready);
		if (!link) {
			if (g_hash_table_size(sessions))
				g_cond_wait_until(&condition, &lock,
					g_get_monotonic_time() +
					250 * G_TIME_SPAN_MILLISECOND);
			else
				g_cond_wait(&condition, &lock);
			continue;
		}

		session = link->data;
		spare = chunk.samples;
		chunk = session->pending;
		session->pending.samples = spare;
		session->pending.count = 0;
		g_atomic_int_inc(&session->refs);
		++session->submitted;
		g_mutex_unlock(&lock);

		wav = chunk_wav(&chunk);
		if (wav) {
			err = recognize(context, session->cancel, wav, text,
					&confidence);
			g_bytes_unref(wav);
		}

		g_mutex_lock(&lock);
		if (err == ECANCELED || !session->active) {
			++session->cancelled;
		}
		else if (err) {
			++session->failures;
			session->failed = true;
			if (session->pending.count) {
				g_queue_unlink(&ready, &session->pending_link);
				session->pending.count = 0;
				++session->dropped;
			}
			report_error = true;
		}
		else if (*text) {
			session->confidence.low += confidence.low;
			session->confidence.medium += confidence.medium;
			session->confidence.high += confidence.high;
			if (session->text[0])
				++session->dropped;
			g_strlcpy(session->text, text, sizeof(session->text));
		}
		else {
			++session->silent;
		}
		g_mutex_unlock(&lock);
		if (report_error)
			warning("gtk: local speech recognizer failed (%m)\n", err);
		session_unref(session);
		g_mutex_lock(&lock);
	}
	g_mutex_unlock(&lock);
	g_main_context_pop_thread_default(context);
	g_main_context_unref(context);
	g_free(chunk.samples);
	return NULL;
}


void captions_init(void)
{
	const char *engine_name = g_getenv("BASICSIP_WHISPER_CLI");
	const char *model_path = g_getenv("BASICSIP_WHISPER_MODEL");
	const char *lang = g_getenv("BASICSIP_WHISPER_LANGUAGE");
	const char *libraries = g_getenv("BASICSIP_WHISPER_LIBRARY_PATH");
	void *buffer;

	if (!model_path || !*model_path)
		return;

	engine = g_find_program_in_path(engine_name && *engine_name ?
					engine_name : "whisper-cli");
	model = g_canonicalize_filename(model_path, NULL);
	language = g_strdup(lang && *lang ? lang : "en");
	if (libraries && *libraries)
		engine_libraries = g_strdup(libraries);
	if (!engine || !g_file_test(model, G_FILE_TEST_IS_REGULAR)) {
		warning("gtk: local captions need a Whisper executable and model\n");
		goto fail;
	}
	buffer = g_try_malloc(MAX_CHUNK_BYTES);
	if (!buffer)
		goto fail;
	sessions = g_hash_table_new(g_direct_hash, g_direct_equal);
	worker = g_thread_try_new("speech-to-text", caption_worker, buffer, NULL);
	if (!worker) {
		g_hash_table_destroy(sessions);
		sessions = NULL;
		g_free(buffer);
		goto fail;
	}

	aufilt_register(baresip_aufiltl(), &filter);
	info("gtk: local incoming speech-to-text ready\n");
	return;

fail:
	g_clear_pointer(&engine, g_free);
	g_clear_pointer(&model, g_free);
	g_clear_pointer(&language, g_free);
	g_clear_pointer(&engine_libraries, g_free);
}


void captions_close(void)
{
	if (!worker)
		return;
	/* GTK call windows stop their sessions before the module joins this
	 * worker. No callbacks enter GTK from the decoder or from the worker. */
	aufilt_unregister(&filter);
	g_mutex_lock(&lock);
	g_clear_pointer(&sessions, g_hash_table_destroy);
	g_cond_signal(&condition);
	g_mutex_unlock(&lock);
	g_thread_join(worker);
	worker = NULL;
	g_clear_pointer(&engine, g_free);
	g_clear_pointer(&model, g_free);
	g_clear_pointer(&language, g_free);
	g_clear_pointer(&engine_libraries, g_free);
	info("gtk: incoming captions decoder lock contentions=%llu\n",
	     (unsigned long long)atomic_exchange_explicit(&contended, 0,
							 memory_order_relaxed));
}


static gboolean poll_panel(gpointer arg)
{
	struct captions_panel *panel = arg;
	struct caption_session *session = panel->session;
	GtkTextBuffer *buffer;
	GtkTextIter start, end;
	char text[MAX_PENDING_TEXT];
	bool failed;

	if (!g_mutex_trylock(&lock))
		return G_SOURCE_CONTINUE;
	g_strlcpy(text, session->text, sizeof(text));
	if (text[0])
		++session->delivered;
	session->text[0] = '\0';
	failed = session->failed;
	g_mutex_unlock(&lock);
	if (failed) {
		gtk_label_set_text(panel->status,
			"Speech recognizer failed. Turn captions off and on to retry.");
		panel->poll = 0;
		return G_SOURCE_REMOVE;
	}
	if (!text[0])
		return G_SOURCE_CONTINUE;

	gtk_label_set_text(panel->status, "Captions on");
	buffer = gtk_text_view_get_buffer(panel->view);
	gtk_text_buffer_get_end_iter(buffer, &end);
	gtk_text_buffer_insert(buffer, &end, text, -1);
	gtk_text_buffer_insert(buffer, &end, "\n", 1);
	if (gtk_text_buffer_get_char_count(buffer) > MAX_TRANSCRIPT_CHARS) {
		gtk_text_buffer_get_start_iter(buffer, &start);
		gtk_text_buffer_get_iter_at_offset(buffer, &end,
			gtk_text_buffer_get_char_count(buffer) -
			MAX_TRANSCRIPT_CHARS);
		gtk_text_iter_forward_line(&end);
		gtk_text_buffer_delete(buffer, &start, &end);
		gtk_text_buffer_get_end_iter(buffer, &end);
	}
	gtk_text_view_scroll_to_iter(panel->view, &end, 0, FALSE, 0, 0);
	return G_SOURCE_CONTINUE;
}


static void stop_panel(struct captions_panel *panel)
{
	if (panel->poll) {
		g_source_remove(panel->poll);
		panel->poll = 0;
	}
	session_stop(panel->audio, panel->session);
	panel->session = NULL;
}


static void toggle_panel(GtkToggleButton *button, gpointer arg)
{
	struct captions_panel *panel = arg;

	if (!gtk_toggle_button_get_active(button)) {
		stop_panel(panel);
		gtk_widget_hide(panel->transcript);
		return;
	}

	gtk_widget_show(panel->transcript);
	gtk_text_buffer_set_text(gtk_text_view_get_buffer(panel->view), "", 0);
	panel->session = session_start(panel->audio);
	if (!panel->session) {
		gtk_label_set_text(panel->status,
			"Captions could not start. Turn them off and on to retry.");
		return;
	}
	gtk_label_set_text(panel->status, "Waiting for incoming speech…");
	panel->poll = gdk_threads_add_timeout(200, poll_panel, panel);
}


struct captions_panel *captions_panel_new(GtkWidget *container,
					  const struct audio *audio)
{
	struct captions_panel *panel = g_new0(struct captions_panel, 1);
	GtkWidget *scroller = gtk_scrolled_window_new(NULL, NULL);

	panel->audio = audio;
	panel->toggle = gtk_check_button_new_with_label("Live captions");
	gtk_widget_set_sensitive(panel->toggle, FALSE);
	gtk_widget_set_tooltip_text(panel->toggle, worker ?
		"Caption this call’s incoming speech on this device" :
		"Configure a local Whisper model to enable captions");
	gtk_widget_set_margin_start(panel->toggle, 12);
	gtk_box_pack_start(GTK_BOX(container), panel->toggle, FALSE, FALSE, 0);
	g_signal_connect(panel->toggle, "toggled", G_CALLBACK(toggle_panel),
			 panel);

	panel->transcript = gtk_box_new(GTK_ORIENTATION_VERTICAL, 6);
	gtk_container_set_border_width(GTK_CONTAINER(panel->transcript), 12);
	panel->status = GTK_LABEL(gtk_label_new(""));
	gtk_label_set_xalign(panel->status, 0);
	gtk_box_pack_start(GTK_BOX(panel->transcript),
			   GTK_WIDGET(panel->status), FALSE, FALSE, 0);
	panel->view = GTK_TEXT_VIEW(gtk_text_view_new());
	gtk_text_view_set_editable(panel->view, FALSE);
	gtk_text_view_set_cursor_visible(panel->view, FALSE);
	gtk_text_view_set_wrap_mode(panel->view, GTK_WRAP_WORD_CHAR);
	atk_object_set_name(gtk_widget_get_accessible(GTK_WIDGET(panel->view)),
			    "Incoming speech transcript");
	gtk_scrolled_window_set_min_content_height(GTK_SCROLLED_WINDOW(scroller),
						   110);
	gtk_container_add(GTK_CONTAINER(scroller), GTK_WIDGET(panel->view));
	gtk_box_pack_start(GTK_BOX(panel->transcript), scroller, TRUE, TRUE, 0);
	gtk_box_pack_start(GTK_BOX(container), panel->transcript, TRUE, TRUE, 0);
	gtk_widget_show_all(panel->transcript);
	gtk_widget_set_no_show_all(panel->transcript, TRUE);
	gtk_widget_hide(panel->transcript);
	return panel;
}


void captions_panel_established(struct captions_panel *panel)
{
	gtk_widget_set_sensitive(panel->toggle, worker && panel->audio);
}


void captions_panel_closed(struct captions_panel *panel)
{
	stop_panel(panel);
	panel->audio = NULL;
	gtk_widget_set_sensitive(panel->toggle, FALSE);
	if (gtk_widget_get_visible(panel->transcript))
		gtk_label_set_text(panel->status, "Call ended");
}


void captions_panel_free(struct captions_panel *panel)
{
	stop_panel(panel);
	g_signal_handlers_disconnect_by_data(panel->toggle, panel);
	g_free(panel);
}
