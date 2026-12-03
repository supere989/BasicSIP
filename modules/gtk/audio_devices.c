/**
 * @file gtk/audio_devices.c GTK PulseAudio route selector
 *
 * PulseAudio enumeration and dialogs belong to the GTK loop. The libre
 * loop applies device routes and its worker writes the preference file.
 */
#include <re.h>
#include <baresip.h>
#include <gtk/gtk.h>
#include <pulse/glib-mainloop.h>
#include <pulse/pulseaudio.h>
#include <limits.h>
#include <string.h>
#include "audio_devices.h"


enum route_id { MICROPHONE, SPEAKER, RINGTONE, ROUTES };

#define DEVICE_LEN 128
#define MODULE_LEN 16
#define GTK_AUDIO_REFRESH 1

static const char *const route_names[] = {"Microphone", "Speaker", "Ringtone"};
static const char prefs_group[] = "Pulse";
static const char defaults[] = "default";
static const char keep_device[] = "@current";
static char stop_worker;

struct route {
	char module[MODULE_LEN];
	char device[DEVICE_LEN];
};

struct apply_request {
	unsigned mask;
	struct route staged[ROUTES];
	char saved[ROUTES][DEVICE_LEN];
	int error;
	int rollback_error;
	bool save_error;
	bool startup_fallback;
};

struct device_entry {
	gchar *name;
	gchar *description;
};

struct gtk_audio_devices {
	gtk_audio_apply_h *apply;
	void *arg;
	gchar *path;
	GAsyncQueue *writes, *replies;
	GThread *writer;
	struct apply_request request;
	char saved[ROUTES][DEVICE_LEN];  /* libre thread */
	struct route current[ROUTES];   /* GTK thread after initialization */
	struct route base[ROUTES];      /* Profile route before applying saved choices */

	GtkWidget *dialog, *status;
	GtkComboBoxText *choices[ROUTES];
	pa_glib_mainloop *pulse_loop;
	pa_context *pulse;
	GPtrArray *sources, *sinks;
	const char *refresh_error;
	unsigned lists_pending;
	unsigned verify_saved;
	unsigned saved_unavailable;
	bool ready;
	bool checking;
	bool applying;
	guint repaint, refresh_timeout, poll_result;
};


static bool valid_device(const char *device)
{
	return device && *device && strlen(device) < DEVICE_LEN &&
		strspn(device, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
			      "0123456789-_.") == strlen(device);
}


static const char *selection(const struct route *route)
{
	if (strcmp(route->module, "pulse"))
		return keep_device;
	return route->device[0] ? route->device : defaults;
}


static void read_routes(struct route routes[ROUTES], const struct config_audio *cfg)
{
	str_ncpy(routes[MICROPHONE].module, cfg->src_mod, MODULE_LEN);
	str_ncpy(routes[MICROPHONE].device, cfg->src_dev, DEVICE_LEN);
	str_ncpy(routes[SPEAKER].module, cfg->play_mod, MODULE_LEN);
	str_ncpy(routes[SPEAKER].device, cfg->play_dev, DEVICE_LEN);
	str_ncpy(routes[RINGTONE].module, cfg->alert_mod, MODULE_LEN);
	str_ncpy(routes[RINGTONE].device, cfg->alert_dev, DEVICE_LEN);
}


static void write_route(struct config_audio *cfg, enum route_id id,
			const struct route *route)
{
	switch (id) {
	case MICROPHONE:
		str_ncpy(cfg->src_mod, route->module, sizeof(cfg->src_mod));
		str_ncpy(cfg->src_dev, route->device, sizeof(cfg->src_dev));
		break;
	case SPEAKER:
		str_ncpy(cfg->play_mod, route->module, sizeof(cfg->play_mod));
		str_ncpy(cfg->play_dev, route->device, sizeof(cfg->play_dev));
		break;
	case RINGTONE:
		str_ncpy(cfg->alert_mod, route->module, sizeof(cfg->alert_mod));
		str_ncpy(cfg->alert_dev, route->device, sizeof(cfg->alert_dev));
		break;
	case ROUTES:
		break;
	}
}


static int change_media(struct audio *audio, unsigned mask,
			 const struct route routes[ROUTES])
{
	struct config_audio *cfg = audio_config(audio);
	int err;
	if (!cfg || !(mask & ((1U << MICROPHONE) | (1U << SPEAKER))))
		return 0;
	if (mask & (1U << MICROPHONE)) {
		err = audio_configure_source(audio, routes[MICROPHONE].module,
					     routes[MICROPHONE].device);
		if (err)
			return err;
	}
	if (mask & (1U << SPEAKER)) {
		err = audio_set_player(audio, routes[SPEAKER].module,
				       routes[SPEAKER].device);
		if (err)
			return err;
	}
	for (unsigned i = MICROPHONE; i <= SPEAKER; ++i) {
		if (mask & (1U << i))
			write_route(cfg, (enum route_id)i, &routes[i]);
	}
	return 0;
}


static int apply_routes(struct apply_request *request)
{
	struct config *config = conf_config();
	struct le *ua_le, *call_le;
	struct audio *audio;
	struct audio_change {
		struct audio *audio;
		struct route previous[ROUTES];
	};
	GArray *changes;
	char ring_command[sizeof("auring ") + DEVICE_LEN];
	int err = 0;

	if (!config)
		return ENOENT;
	if ((request->mask & (1U << MICROPHONE)) &&
	    !ausrc_find(baresip_ausrcl(), "pulse"))
		return ENOTSUP;
	if ((request->mask & ((1U << SPEAKER) | (1U << RINGTONE))) &&
	    !auplay_find(baresip_auplayl(), "pulse"))
		return ENOTSUP;

	changes = g_array_new(FALSE, FALSE, sizeof(struct audio_change));
	if (request->mask & ((1U << MICROPHONE) | (1U << SPEAKER))) {
		for (ua_le = list_head(uag_list()); ua_le; ua_le = ua_le->next) {
			for (call_le = list_head(ua_calls(ua_le->data)); call_le;
			     call_le = call_le->next) {
				struct audio_change change;
				audio = call_audio(call_le->data);
				if (!audio)
					continue;
				change.audio = audio;
				read_routes(change.previous, audio_config(audio));
				g_array_append_val(changes, change);
				err = change_media(audio, request->mask, request->staged);
				if (err)
					goto rollback;
			}
		}
	}
	if (request->mask & (1U << RINGTONE)) {
		g_snprintf(ring_command, sizeof(ring_command), "auring %s",
			   request->staged[RINGTONE].device);
		err = cmd_process_long(baresip_commands(), ring_command,
				       strlen(ring_command), NULL, NULL);
		if (err)
			goto rollback;
	}
	for (unsigned i = 0; i < ROUTES; ++i) {
		if (request->mask & (1U << i))
			write_route(&config->audio, (enum route_id)i, &request->staged[i]);
	}
	g_array_unref(changes);
	return 0;

rollback:
	for (guint i = changes->len; i > 0; --i) {
		const struct audio_change *change = &g_array_index(changes, struct audio_change, i - 1);
		int rollback = change_media(change->audio, request->mask, change->previous);
		if (rollback)
			request->rollback_error = rollback;
	}
	g_array_unref(changes);
	return err;
}


static gboolean save_preferences(struct gtk_audio_devices *devices,
				  const struct apply_request *request)
{
	GKeyFile *file = g_key_file_new();
	gchar *data;
	gsize size;
	GError *error = NULL;
	gboolean saved;

	for (unsigned i = 0; i < ROUTES; ++i) {
		if (request->saved[i][0])
			g_key_file_set_string(file, prefs_group, route_names[i], request->saved[i]);
	}
	data = g_key_file_to_data(file, &size, NULL);
#if GLIB_CHECK_VERSION(2,66,0)
	saved = g_file_set_contents_full(devices->path, data, size,
		G_FILE_SET_CONTENTS_CONSISTENT | G_FILE_SET_CONTENTS_DURABLE, 0600, &error);
#else
	saved = g_file_set_contents(devices->path, data, size, &error);
#endif
	g_free(data);
	g_key_file_free(file);
	if (!saved) {
		warning("gtk: could not save audio devices (%s)\n", error->message);
		g_error_free(error);
	}
	return saved;
}


static gpointer write_preferences(gpointer arg)
{
	struct gtk_audio_devices *devices = arg;
	gpointer item;
	while ((item = g_async_queue_pop(devices->writes)) != &stop_worker) {
		struct apply_request *request = item;
		request->save_error = !save_preferences(devices, request);
		if (!request->save_error)
			info("gtk: audio preferences saved\n");
		g_async_queue_push(devices->replies, request);
	}
	return NULL;
}


void gtk_audio_devices_apply(struct gtk_audio_devices *devices)
{
	struct apply_request *request = &devices->request;
	request->error = apply_routes(request);
	if (request->error) {
		warning("gtk: audio route apply failed (%m), rollback %m\n",
			request->error, request->rollback_error);
		g_async_queue_push(devices->replies, request);
		return;
	}
	if (request->startup_fallback) {
		info("gtk: unavailable saved audio routes replaced for this session\n");
		g_async_queue_push(devices->replies, request);
		return;
	}
	for (unsigned i = 0; i < ROUTES; ++i) {
		if (request->mask & (1U << i)) {
			str_ncpy(devices->saved[i], request->staged[i].device, DEVICE_LEN);
			info("gtk: applied Pulse %s route\n", route_names[i]);
		}
		str_ncpy(request->saved[i], devices->saved[i], DEVICE_LEN);
	}
	g_async_queue_push(devices->writes, request);
}


static void load_preferences(struct gtk_audio_devices *devices)
{
	struct config_audio *cfg = &conf_config()->audio;
	GKeyFile *file = g_key_file_new();
	GError *error = NULL;
	const struct ausrc *source = ausrc_find(baresip_ausrcl(), "pulse");
	const struct auplay *player = auplay_find(baresip_auplayl(), "pulse");

	read_routes(devices->base, cfg);
	if (g_key_file_load_from_file(file, devices->path, G_KEY_FILE_NONE, &error)) {
		for (unsigned i = 0; i < ROUTES; ++i) {
			struct route saved = {"pulse", ""};
			gchar *device = g_key_file_get_string(file, prefs_group, route_names[i], NULL);
			bool pulse_loaded = i == MICROPHONE ? source != NULL : player != NULL;
			if (valid_device(device)) {
				str_ncpy(devices->saved[i], device, DEVICE_LEN);
				if (pulse_loaded) {
					str_ncpy(saved.device, device, DEVICE_LEN);
					write_route(cfg, (enum route_id)i, &saved);
					if (strcmp(device, defaults))
						devices->verify_saved |= 1U << i;
					info("gtk: restored Pulse %s route\n", route_names[i]);
				}
				else {
					devices->saved_unavailable |= 1U << i;
					warning("gtk: saved Pulse %s is unavailable\n", route_names[i]);
				}
			}
			else if (device) {
				warning("gtk: ignored invalid saved %s route\n", route_names[i]);
			}
			g_free(device);
		}
	}
	else if (!g_error_matches(error, G_FILE_ERROR, G_FILE_ERROR_NOENT)) {
		warning("gtk: could not read audio device preferences (%s)\n", error->message);
	}
	g_clear_error(&error);
	g_key_file_free(file);
	read_routes(devices->current, cfg);
}


static void set_sensitive(struct gtk_audio_devices *devices)
{
	bool selectable = devices->ready && !devices->applying;
	for (unsigned i = 0; i < ROUTES; ++i)
		gtk_widget_set_sensitive(GTK_WIDGET(devices->choices[i]), selectable);
	gtk_dialog_set_response_sensitive(GTK_DIALOG(devices->dialog), GTK_RESPONSE_APPLY, selectable);
	gtk_dialog_set_response_sensitive(GTK_DIALOG(devices->dialog), GTK_AUDIO_REFRESH, !devices->applying);
}


static const struct device_entry *find_device(GPtrArray *entries, const char *name)
{
	for (guint i = 0; i < entries->len; ++i) {
		const struct device_entry *entry = g_ptr_array_index(entries, i);
		if (!strcmp(entry->name, name))
			return entry;
	}
	return NULL;
}


static void verify_restored_routes(struct gtk_audio_devices *devices)
{
	struct apply_request *request = &devices->request;
	int err;
	if (!devices->ready) {
		devices->applying = false;
		return;
	}
	memset(request, 0, sizeof(*request));
	request->startup_fallback = true;
	for (unsigned i = 0; i < ROUTES; ++i) {
		GPtrArray *entries = i == MICROPHONE ? devices->sources : devices->sinks;
		struct route fallback = {"pulse", "default"};
		if (!(devices->verify_saved & (1U << i)) ||
		    find_device(entries, devices->current[i].device))
			continue;
		if (!strcmp(devices->base[i].module, "pulse") &&
		    find_device(entries, devices->base[i].device))
			fallback = devices->base[i];
		request->staged[i] = fallback;
		request->mask |= 1U << i;
		devices->saved_unavailable |= 1U << i;
		warning("gtk: saved Pulse %s is unavailable\n", route_names[i]);
	}
	devices->verify_saved = 0;
	devices->applying = request->mask != 0;
	if (devices->applying) {
		err = devices->apply(devices->arg);
		if (err) {
			devices->applying = false;
			warning("gtk: could not queue audio device fallback (%m)\n", err);
		}
	}
}


static void refresh_widget(struct gtk_audio_devices *devices, unsigned id)
{
	GtkComboBoxText *combo = devices->choices[id];
	GPtrArray *entries = id == MICROPHONE ? devices->sources : devices->sinks;
	const char *active = selection(&devices->current[id]);

	gtk_combo_box_text_remove_all(combo);
	gtk_combo_box_text_append(combo, defaults, "System Default");
	for (guint i = 0; i < entries->len; ++i) {
		const struct device_entry *entry = g_ptr_array_index(entries, i);
		gchar *label = g_strdup_printf("%s (%s)", entry->description, entry->name);
		gtk_combo_box_text_append(combo, entry->name, label);
		g_free(label);
	}
	if (!strcmp(active, keep_device)) {
		const struct route *route = &devices->current[id];
		gchar *label = g_strdup_printf("Keep current (%s%s%s)", route->module,
			route->device[0] ? ", " : "", route->device);
		gtk_combo_box_text_append(combo, keep_device, label);
		g_free(label);
	}
	else if (strcmp(active, defaults) && !find_device(entries, active)) {
		gchar *label = g_strdup_printf("Unavailable (%s)", active);
		gtk_combo_box_text_append(combo, active, label);
		g_free(label);
	}
	gtk_combo_box_set_active_id(GTK_COMBO_BOX(combo), active);
}


static void queue_validated_apply(struct gtk_audio_devices *devices)
{
	struct apply_request *request = &devices->request;
	bool valid = devices->ready;
	int err;
	devices->checking = false;
	for (unsigned i = 0; i < ROUTES; ++i) {
		GPtrArray *entries = i == MICROPHONE ? devices->sources : devices->sinks;
		const char *requested = request->staged[i].device;
		if ((request->mask & (1U << i)) && strcmp(requested, defaults) &&
		    !find_device(entries, requested))
			valid = false;
	}
	if (!valid) {
		devices->applying = false;
		if (devices->ready) {
			for (unsigned i = 0; i < ROUTES; ++i)
				refresh_widget(devices, i);
		}
		warning("gtk: rejected unavailable Pulse route before applying\n");
		gtk_label_set_text(GTK_LABEL(devices->status), devices->refresh_error ?
			devices->refresh_error : "A selected audio device disconnected. Select a device and try again.");
		return;
	}
	err = devices->apply(devices->arg);
	if (err) {
		devices->applying = false;
		warning("gtk: could not queue audio device update (%m)\n", err);
		gtk_label_set_text(GTK_LABEL(devices->status), "Could not queue the audio device update.");
	}
	else {
		info("gtk: queued audio device update\n");
		gtk_label_set_text(GTK_LABEL(devices->status), "Applying audio devices…");
	}
}


static gboolean render_device_lists(gpointer arg)
{
	struct gtk_audio_devices *devices = arg;
	devices->repaint = 0;
	if (devices->verify_saved && (devices->ready || devices->refresh_error))
		verify_restored_routes(devices);
	if (!devices->dialog)
		return G_SOURCE_REMOVE;
	if (devices->checking && (devices->ready || devices->refresh_error)) {
		queue_validated_apply(devices);
		set_sensitive(devices);
		return G_SOURCE_REMOVE;
	}
	if (devices->ready && !devices->applying) {
		for (unsigned i = 0; i < ROUTES; ++i)
			refresh_widget(devices, i);
	}
	if (!devices->applying) {
		const char *message = devices->refresh_error;
		if (!message)
			message = !devices->ready ? "Looking for PulseAudio devices…" :
				devices->saved_unavailable ? "A saved device was unavailable. Review the active routes."
						   : "Choose audio devices, then select Apply.";
		gtk_label_set_text(GTK_LABEL(devices->status), message);
	}
	set_sensitive(devices);
	return G_SOURCE_REMOVE;
}


static void schedule_repaint(struct gtk_audio_devices *devices)
{
	if (!devices->repaint)
		devices->repaint = gdk_threads_add_idle(render_device_lists, devices);
}


static void refresh_finished(struct gtk_audio_devices *devices, const char *error)
{
	if (devices->refresh_timeout) {
		g_source_remove(devices->refresh_timeout);
		devices->refresh_timeout = 0;
	}
	devices->ready = !error;
	devices->refresh_error = error;
	if (error)
		warning("gtk: Pulse device refresh failed: %s\n", error);
	else
		info("gtk: Pulse device refresh found %u inputs and %u outputs\n",
		     devices->sources->len, devices->sinks->len);
	schedule_repaint(devices);
}


static void collect_device(struct gtk_audio_devices *devices, GPtrArray *entries,
			   const char *name, const char *description, int eol)
{
	struct device_entry *entry;
	if (!devices->lists_pending || !devices->refresh_timeout)
		return;
	if (eol) {
		if (eol < 0) {
			devices->lists_pending = 0;
			refresh_finished(devices, "PulseAudio could not list the devices.");
		}
		else if (--devices->lists_pending == 0) {
			refresh_finished(devices, NULL);
		}
		return;
	}
	if (!valid_device(name)) {
		warning("gtk: ignored Pulse device with an unsupported identifier\n");
		return;
	}
	if (!strcmp(name, defaults) || find_device(entries, name))
		return;
	entry = g_new0(struct device_entry, 1);
	entry->name = g_strdup(name);
	entry->description = description && *description ? g_utf8_make_valid(description, -1) : g_strdup(name);
	g_ptr_array_add(entries, entry);
}


static void source_info(pa_context *pulse, const pa_source_info *info, int eol, void *arg)
{
	struct gtk_audio_devices *devices = arg;
	(void)pulse;
	collect_device(devices, devices->sources, info ? info->name : NULL,
		       info ? info->description : NULL, eol);
}


static void sink_info(pa_context *pulse, const pa_sink_info *info, int eol, void *arg)
{
	struct gtk_audio_devices *devices = arg;
	(void)pulse;
	collect_device(devices, devices->sinks, info ? info->name : NULL,
		       info ? info->description : NULL, eol);
}


static void pulse_state(pa_context *pulse, void *arg)
{
	struct gtk_audio_devices *devices = arg;
	pa_operation *source, *sink;
	switch (pa_context_get_state(pulse)) {
	case PA_CONTEXT_READY:
		devices->lists_pending = 2;
		source = pa_context_get_source_info_list(pulse, source_info, devices);
		sink = pa_context_get_sink_info_list(pulse, sink_info, devices);
		if (!source || !sink) {
			devices->lists_pending = 0;
			refresh_finished(devices, "PulseAudio could not list the devices.");
		}
		if (source)
			pa_operation_unref(source);
		if (sink)
			pa_operation_unref(sink);
		break;
	case PA_CONTEXT_FAILED:
	case PA_CONTEXT_TERMINATED:
		refresh_finished(devices, "PulseAudio is unavailable. Select Refresh to try again.");
		break;
	default:
		break;
	}
}


static void close_pulse(struct gtk_audio_devices *devices)
{
	if (devices->refresh_timeout) {
		g_source_remove(devices->refresh_timeout);
		devices->refresh_timeout = 0;
	}
	devices->lists_pending = 0;
	if (devices->pulse) {
		pa_context_set_state_callback(devices->pulse, NULL, NULL);
		pa_context_disconnect(devices->pulse);
		pa_context_unref(devices->pulse);
		devices->pulse = NULL;
	}
	if (devices->pulse_loop) {
		pa_glib_mainloop_free(devices->pulse_loop);
		devices->pulse_loop = NULL;
	}
}


static gboolean pulse_refresh_expired(gpointer arg)
{
	struct gtk_audio_devices *devices = arg;
	devices->refresh_timeout = 0;
	close_pulse(devices);
	refresh_finished(devices, "PulseAudio did not respond. Select Refresh to try again.");
	return G_SOURCE_REMOVE;
}


static void refresh_devices(struct gtk_audio_devices *devices)
{
	close_pulse(devices);
	devices->ready = false;
	devices->refresh_error = NULL;
	g_ptr_array_set_size(devices->sources, 0);
	g_ptr_array_set_size(devices->sinks, 0);
	schedule_repaint(devices);
	devices->pulse_loop = pa_glib_mainloop_new(g_main_context_default());
	if (devices->pulse_loop)
		devices->pulse = pa_context_new(pa_glib_mainloop_get_api(devices->pulse_loop),
					       "BasicSIP Audio Devices");
	if (!devices->pulse) {
		refresh_finished(devices, "Could not initialize the PulseAudio connection.");
		return;
	}
	devices->refresh_timeout = gdk_threads_add_timeout_seconds(4, pulse_refresh_expired, devices);
	pa_context_set_state_callback(devices->pulse, pulse_state, devices);
	if (pa_context_connect(devices->pulse, NULL, PA_CONTEXT_NOAUTOSPAWN, NULL) < 0 && devices->refresh_timeout)
		refresh_finished(devices, "PulseAudio is unavailable. Select Refresh to try again.");
}


static gboolean receive_apply_result(gpointer arg)
{
	struct gtk_audio_devices *devices = arg;
	struct apply_request *request = g_async_queue_try_pop(devices->replies);
	const char *message;
	gchar *details = NULL;
	if (!request)
		return G_SOURCE_CONTINUE;
	devices->applying = false;
	if (request->error) {
		details = g_strdup_printf("Unable to change audio devices. %s%s",
			g_strerror(request->error), request->rollback_error ?
			". Some previous routes could not be restored." : ".");
		message = details;
	}
	else {
		for (unsigned i = 0; i < ROUTES; ++i) {
			if (request->mask & (1U << i))
				devices->current[i] = request->staged[i];
		}
		if (request->startup_fallback) {
			message = "A saved device was unavailable. Review the active routes.";
		}
		else {
			devices->saved_unavailable &= ~request->mask;
			message = request->save_error ? "Audio devices changed. Preferences could not be saved."
						      : "Audio devices saved";
		}
	}
	if (devices->dialog) {
		if (request->startup_fallback && devices->ready) {
			for (unsigned i = 0; i < ROUTES; ++i)
				refresh_widget(devices, i);
		}
		gtk_label_set_text(GTK_LABEL(devices->status), message);
		set_sensitive(devices);
	}
	g_free(details);
	return G_SOURCE_CONTINUE;
}


static void apply_selected(struct gtk_audio_devices *devices)
{
	struct apply_request *request = &devices->request;
	if (!devices->ready || devices->applying)
		return;
	memset(request, 0, sizeof(*request));
	for (unsigned i = 0; i < ROUTES; ++i) {
		const char *selected = gtk_combo_box_get_active_id(GTK_COMBO_BOX(devices->choices[i]));
		GPtrArray *entries = i == MICROPHONE ? devices->sources : devices->sinks;
		if (!selected || !strcmp(selected, selection(&devices->current[i])))
			continue;
		if (!valid_device(selected) || (strcmp(selected, defaults) && !find_device(entries, selected))) {
			gtk_label_set_text(GTK_LABEL(devices->status), "A selected device is unavailable. Select Refresh.");
			return;
		}
		request->mask |= 1U << i;
		str_ncpy(request->staged[i].module, "pulse", MODULE_LEN);
		str_ncpy(request->staged[i].device, selected, DEVICE_LEN);
	}
	if (!request->mask) {
		gtk_label_set_text(GTK_LABEL(devices->status), "Audio devices are already selected.");
		return;
	}
	devices->applying = true;
	devices->checking = true;
	gtk_label_set_text(GTK_LABEL(devices->status), "Checking PulseAudio devices…");
	refresh_devices(devices);
	set_sensitive(devices);
}


static void dialog_response(GtkDialog *dialog, gint response, gpointer arg)
{
	struct gtk_audio_devices *devices = arg;
	switch (response) {
	case GTK_AUDIO_REFRESH:
		refresh_devices(devices);
		break;
	case GTK_RESPONSE_APPLY:
		apply_selected(devices);
		break;
	default:
		gtk_widget_hide(GTK_WIDGET(dialog));
		break;
	}
}


void gtk_audio_devices_start_ui(struct gtk_audio_devices *devices)
{
	if (!devices)
		return;
	devices->poll_result = gdk_threads_add_timeout(100, receive_apply_result, devices);
	if (devices->verify_saved) {
		devices->applying = true;
		refresh_devices(devices);
	}
}


void gtk_audio_devices_show(struct gtk_audio_devices *devices, GtkWindow *parent)
{
	GtkWidget *container, *grid;
	if (!devices || !devices->writer)
		return;
	if (devices->dialog) {
		if (!gtk_widget_get_visible(devices->dialog))
			gtk_widget_show(devices->dialog);
		gtk_window_present(GTK_WINDOW(devices->dialog));
		if (!devices->applying)
			refresh_devices(devices);
		return;
	}
	devices->dialog = gtk_dialog_new_with_buttons("Audio Devices", parent, 0,
		"Refresh", GTK_AUDIO_REFRESH, "Apply", GTK_RESPONSE_APPLY, "Close", GTK_RESPONSE_CLOSE, NULL);
	gtk_window_set_default_size(GTK_WINDOW(devices->dialog), 560, -1);
	container = gtk_dialog_get_content_area(GTK_DIALOG(devices->dialog));
	grid = gtk_grid_new();
	gtk_grid_set_column_spacing(GTK_GRID(grid), 12);
	gtk_grid_set_row_spacing(GTK_GRID(grid), 8);
	gtk_container_set_border_width(GTK_CONTAINER(grid), 12);
	gtk_container_add(GTK_CONTAINER(container), grid);
	for (unsigned i = 0; i < ROUTES; ++i) {
		GtkWidget *label = gtk_label_new(route_names[i]);
		GtkWidget *choice = gtk_combo_box_text_new();
		devices->choices[i] = GTK_COMBO_BOX_TEXT(choice);
		gtk_widget_set_halign(label, GTK_ALIGN_START);
		gtk_widget_set_hexpand(choice, TRUE);
		gtk_label_set_mnemonic_widget(GTK_LABEL(label), choice);
		atk_object_set_name(gtk_widget_get_accessible(choice), route_names[i]);
		gtk_grid_attach(GTK_GRID(grid), label, 0, (gint)i, 1, 1);
		gtk_grid_attach(GTK_GRID(grid), choice, 1, (gint)i, 1, 1);
	}
	devices->status = gtk_label_new(NULL);
	gtk_label_set_xalign(GTK_LABEL(devices->status), 0);
	gtk_label_set_line_wrap(GTK_LABEL(devices->status), TRUE);
	gtk_grid_attach(GTK_GRID(grid), devices->status, 0, ROUTES, 2, 1);
	g_signal_connect(devices->dialog, "response", G_CALLBACK(dialog_response), devices);
	set_sensitive(devices);
	gtk_widget_show_all(devices->dialog);
	if (!devices->applying)
		refresh_devices(devices);
}


static void entry_free(gpointer arg)
{
	struct device_entry *entry = arg;
	g_free(entry->name);
	g_free(entry->description);
	g_free(entry);
}


int gtk_audio_devices_alloc(struct gtk_audio_devices **result, gtk_audio_apply_h *apply, void *arg)
{
	struct gtk_audio_devices *devices;
	char config[PATH_MAX];
	GError *error = NULL;
	int err = conf_path_get(config, sizeof(config));
	if (err)
		return err;
	if (!conf_config())
		return ENOENT;
	devices = g_new0(struct gtk_audio_devices, 1);
	devices->apply = apply;
	devices->arg = arg;
	devices->path = g_build_filename(config, "audio-devices.ini", NULL);
	devices->writes = g_async_queue_new();
	devices->replies = g_async_queue_new();
	devices->sources = g_ptr_array_new_with_free_func(entry_free);
	devices->sinks = g_ptr_array_new_with_free_func(entry_free);
	devices->writer = g_thread_try_new("audio-preferences", write_preferences, devices, &error);
	if (!devices->writer) {
		warning("gtk: could not start audio preferences worker (%s)\n", error->message);
		g_error_free(error);
		gtk_audio_devices_free(devices);
		return EAGAIN;
	}
	load_preferences(devices);
	*result = devices;
	return 0;
}


void gtk_audio_devices_close_ui(struct gtk_audio_devices *devices)
{
	if (!devices)
		return;
	close_pulse(devices);
	if (devices->repaint)
		g_source_remove(devices->repaint);
	if (devices->poll_result)
		g_source_remove(devices->poll_result);
	if (devices->dialog)
		gtk_widget_destroy(devices->dialog);
}


void gtk_audio_devices_free(struct gtk_audio_devices *devices)
{
	if (!devices)
		return;
	if (devices->writer) {
		g_async_queue_push(devices->writes, &stop_worker);
		g_thread_join(devices->writer);
	}
	g_async_queue_unref(devices->writes);
	g_async_queue_unref(devices->replies);
	g_ptr_array_unref(devices->sources);
	g_ptr_array_unref(devices->sinks);
	g_free(devices->path);
	g_free(devices);
}
