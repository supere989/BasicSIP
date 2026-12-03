/**
 * @file gtk/audio_devices.h GTK PulseAudio route selector
 */

struct gtk_audio_devices;
typedef int (gtk_audio_apply_h)(void *arg);

#ifdef GTK_WITH_PULSE
int gtk_audio_devices_alloc(struct gtk_audio_devices **devices,
			    gtk_audio_apply_h *apply, void *arg);
void gtk_audio_devices_start_ui(struct gtk_audio_devices *devices);
void gtk_audio_devices_show(struct gtk_audio_devices *devices,
			    GtkWindow *parent);
void gtk_audio_devices_apply(struct gtk_audio_devices *devices);
void gtk_audio_devices_close_ui(struct gtk_audio_devices *devices);
void gtk_audio_devices_free(struct gtk_audio_devices *devices);
#endif
