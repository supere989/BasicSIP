/**
 * @file gtk/tray.h Native StatusNotifierItem support
 */

struct gtk_tray;
typedef void (gtk_tray_available_h)(gboolean available, gpointer arg);
typedef void (gtk_tray_activate_h)(const gchar *token, gpointer arg);

struct gtk_tray *gtk_tray_start(GDBusConnection *bus,
			       gtk_tray_available_h *available,
			       gtk_tray_activate_h *activate, gpointer arg);
gboolean gtk_tray_is_available(const struct gtk_tray *tray);
void gtk_tray_stop(struct gtk_tray *tray);
