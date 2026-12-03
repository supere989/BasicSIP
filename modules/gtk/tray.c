/**
 * @file gtk/tray.c GTK StatusNotifierItem for Wayland and X11 desktops
 *
 * Watcher, method and availability callbacks run on the GTK main context.
 * Track the unique watcher owner and host revision so late replies cannot
 * enable hiding after the desktop has lost its tray.
 */
#include <re.h>
#include <baresip.h>
#include <gtk/gtk.h>
#include <gio/gio.h>
#include <string.h>
#include "tray.h"


#define ITEM_PATH "/StatusNotifierItem"
#define ITEM_IFACE "org.kde.StatusNotifierItem"
#define WATCHER_PATH "/StatusNotifierWatcher"
#define WATCHER_IFACE "org.kde.StatusNotifierWatcher"
#define ICON_NAME "call-start-symbolic"
#define SIZE 24

static const gchar xml[] =
	"<node><interface name='" ITEM_IFACE "'>"
	"<property name='Category' type='s' access='read'/>"
	"<property name='Id' type='s' access='read'/>"
	"<property name='Title' type='s' access='read'/>"
	"<property name='Status' type='s' access='read'/>"
	"<property name='WindowId' type='i' access='read'/>"
	"<property name='IconThemePath' type='s' access='read'/>"
	"<property name='Menu' type='o' access='read'/>"
	"<property name='ItemIsMenu' type='b' access='read'/>"
	"<property name='IconName' type='s' access='read'/>"
	"<property name='IconPixmap' type='a(iiay)' access='read'/>"
	"<property name='OverlayIconName' type='s' access='read'/>"
	"<property name='OverlayIconPixmap' type='a(iiay)' access='read'/>"
	"<property name='AttentionIconName' type='s' access='read'/>"
	"<property name='AttentionIconPixmap' type='a(iiay)' access='read'/>"
	"<property name='AttentionMovieName' type='s' access='read'/>"
	"<property name='ToolTip' type='(sa(iiay)ss)' access='read'/>"
	"<method name='ProvideXdgActivationToken'><arg type='s' direction='in'/></method>"
	"<method name='Activate'><arg type='i' direction='in'/><arg type='i' direction='in'/></method>"
	"<method name='SecondaryActivate'><arg type='i' direction='in'/><arg type='i' direction='in'/></method>"
	"<method name='ContextMenu'><arg type='i' direction='in'/><arg type='i' direction='in'/></method>"
	"<method name='Scroll'><arg type='i' direction='in'/><arg type='s' direction='in'/></method>"
	"</interface></node>";

struct gtk_tray {
	GDBusConnection *bus;
	GDBusNodeInfo *introspection;
	GVariant *pixmap;
	GCancellable *cancel;
	gtk_tray_available_h *available;
	gtk_tray_activate_h *activate;
	gpointer arg;
	gchar *owner;
	gchar *token;
	gint64 token_time;
	guint object, watch, signals, pending;
	guint generation, host_revision;
	gboolean registered, ready, closing;
};

struct tray_request {
	struct gtk_tray *tray;
	guint generation, host_revision;
};


static GVariant *tray_pixmap(void)
{
	GdkPixbuf *icon = gtk_icon_theme_load_icon(gtk_icon_theme_get_default(),
		ICON_NAME, SIZE, GTK_ICON_LOOKUP_FORCE_SIZE, NULL);
	GVariantBuilder result;
	GVariant *bytes;
	gint width = SIZE, height = SIZE;
	guint8 *pixels;

	if (icon) {
		const guint8 *source = gdk_pixbuf_get_pixels(icon);
		gint channels = gdk_pixbuf_get_n_channels(icon);
		gint stride = gdk_pixbuf_get_rowstride(icon);
		width = gdk_pixbuf_get_width(icon);
		height = gdk_pixbuf_get_height(icon);
		pixels = g_new(guint8, (gsize)width * height * 4);
		for (gint y = 0; y < height; ++y) {
			for (gint x = 0; x < width; ++x) {
				const guint8 *rgb = source + y * stride + x * channels;
				guint8 *argb = pixels + (y * width + x) * 4;
				argb[0] = channels == 4 ? rgb[3] : 255;
				memcpy(argb + 1, rgb, 3);
			}
		}
		g_object_unref(icon);
	}
	else {
		/* Fallback handset if the GTK icon theme has no phone symbol. */
		cairo_surface_t *surface = cairo_image_surface_create(CAIRO_FORMAT_ARGB32, SIZE, SIZE);
		cairo_t *drawing = cairo_create(surface);
		const guint8 *source;
		gint stride = cairo_image_surface_get_stride(surface);

		cairo_set_source_rgb(drawing, 0.20, 0.47, 0.76);
		cairo_set_line_width(drawing, 5);
		cairo_set_line_cap(drawing, CAIRO_LINE_CAP_ROUND);
		cairo_move_to(drawing, 6, 5);
		cairo_curve_to(drawing, 5, 10, 14, 19, 19, 18);
		cairo_stroke(drawing);
		cairo_set_line_width(drawing, 6);
		cairo_move_to(drawing, 6, 5);
		cairo_line_to(drawing, 8, 8);
		cairo_move_to(drawing, 16, 16);
		cairo_line_to(drawing, 19, 18);
		cairo_stroke(drawing);
		cairo_destroy(drawing);
		cairo_surface_flush(surface);
		source = cairo_image_surface_get_data(surface);
		pixels = g_new(guint8, SIZE * SIZE * 4);
		for (gint y = 0; y < SIZE; ++y) {
			for (gint x = 0; x < SIZE; ++x) {
				guint32 argb;
				memcpy(&argb, source + y * stride + x * 4, 4);
				argb = GUINT32_TO_BE(argb);
				memcpy(pixels + (y * SIZE + x) * 4, &argb, 4);
			}
		}
		cairo_surface_destroy(surface);
	}
	bytes = g_variant_new_from_data(G_VARIANT_TYPE("ay"), pixels,
		(gsize)width * height * 4, TRUE, g_free, pixels);
	g_variant_builder_init(&result, G_VARIANT_TYPE("a(iiay)"));
	g_variant_builder_add(&result, "(ii@ay)", width, height, bytes);
	return g_variant_ref_sink(g_variant_builder_end(&result));
}


static GVariant *get_item_property(GDBusConnection *bus, const gchar *sender,
				  const gchar *path, const gchar *interface,
				  const gchar *name, GError **error, gpointer arg)
{
	struct gtk_tray *tray = arg;
	(void)bus; (void)sender; (void)path; (void)interface;
	if (!strcmp(name, "Category"))
		return g_variant_new_string("Communications");
	if (!strcmp(name, "Id") || !strcmp(name, "Title"))
		return g_variant_new_string("BasicSIP");
	if (!strcmp(name, "Status"))
		return g_variant_new_string("Active");
	if (!strcmp(name, "WindowId"))
		return g_variant_new_int32(0);
	if (!strcmp(name, "Menu"))
		return g_variant_new_object_path("/");
	if (!strcmp(name, "ItemIsMenu"))
		return g_variant_new_boolean(FALSE);
	if (!strcmp(name, "IconName"))
		return g_variant_new_string(ICON_NAME);
	if (!strcmp(name, "IconPixmap"))
		return g_variant_ref(tray->pixmap);
	if (!strcmp(name, "ToolTip"))
		return g_variant_new("(s@a(iiay)ss)", ICON_NAME,
			g_variant_ref(tray->pixmap), "BasicSIP", "Show BasicSIP windows");
	if (!strcmp(name, "OverlayIconPixmap") || !strcmp(name, "AttentionIconPixmap"))
		return g_variant_new_array(G_VARIANT_TYPE("(iiay)"), NULL, 0);
	if (!strcmp(name, "OverlayIconName") || !strcmp(name, "AttentionIconName") ||
	    !strcmp(name, "AttentionMovieName") || !strcmp(name, "IconThemePath"))
		return g_variant_new_string("");
	g_set_error(error, G_DBUS_ERROR, G_DBUS_ERROR_UNKNOWN_PROPERTY,
		    "Unknown StatusNotifierItem property %s", name);
	return NULL;
}


static void item_method(GDBusConnection *bus, const gchar *sender,
			const gchar *path, const gchar *interface, const gchar *method,
			GVariant *parameters, GDBusMethodInvocation *call, gpointer arg)
{
	struct gtk_tray *tray = arg;
	(void)bus; (void)sender; (void)path; (void)interface;
	if (!strcmp(method, "ProvideXdgActivationToken")) {
		const gchar *token;
		g_variant_get(parameters, "(&s)", &token);
		g_clear_pointer(&tray->token, g_free);
		if (*token && strlen(token) <= 1024) {
			tray->token = g_strdup(token);
			tray->token_time = g_get_monotonic_time();
		}
	}
	else if (!strcmp(method, "Activate") || !strcmp(method, "SecondaryActivate") ||
		 !strcmp(method, "ContextMenu")) {
		gchar *token = g_steal_pointer(&tray->token);
		if (!tray->closing) {
			tray->activate(token && g_get_monotonic_time() - tray->token_time <
				       3 * G_TIME_SPAN_SECOND ? token : NULL, tray->arg);
			info("gtk: system tray activation\n");
		}
		g_free(token);
	}
	g_dbus_method_invocation_return_value(call, NULL);
}


static const GDBusInterfaceVTable item_vtable = {
	.method_call = item_method,
	.get_property = get_item_property,
};


static void set_ready(struct gtk_tray *tray, gboolean ready)
{
	if (tray->ready == ready)
		return;
	tray->ready = ready;
	info("gtk: system tray host %s\n", ready ? "available" : "unavailable");
	tray->available(ready, tray->arg);
}


static void watcher_call(struct gtk_tray *tray, const gchar *iface,
			 const gchar *method, GVariant *args,
			 const GVariantType *result, GAsyncReadyCallback done)
{
	struct tray_request *request = g_new(struct tray_request, 1);
	request->tray = tray;
	request->generation = tray->generation;
	request->host_revision = tray->host_revision;
	++tray->pending;
	g_dbus_connection_call(tray->bus, tray->owner, WATCHER_PATH, iface, method,
		args, result, G_DBUS_CALL_FLAGS_NO_AUTO_START, 2500, tray->cancel, done, request);
}


static void host_answer(GObject *bus, GAsyncResult *done, gpointer arg)
{
	struct tray_request *request = arg;
	struct gtk_tray *tray = request->tray;
	GError *error = NULL;
	GVariant *reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(bus), done, &error);
	if (!tray->closing && request->generation == tray->generation &&
	    request->host_revision == tray->host_revision) {
		GVariant *value = NULL;
		if (reply)
			g_variant_get(reply, "(v)", &value);
		set_ready(tray, value && g_variant_is_of_type(value, G_VARIANT_TYPE_BOOLEAN) &&
			       g_variant_get_boolean(value));
		g_clear_pointer(&value, g_variant_unref);
		if (error)
			warning("gtk: system tray host check failed (%s)\n", error->message);
	}
	g_clear_pointer(&reply, g_variant_unref);
	g_clear_error(&error);
	--tray->pending;
	g_free(request);
}


static void query_host(struct gtk_tray *tray)
{
	watcher_call(tray, "org.freedesktop.DBus.Properties", "Get",
		g_variant_new("(ss)", WATCHER_IFACE, "IsStatusNotifierHostRegistered"),
		G_VARIANT_TYPE("(v)"), host_answer);
}


static void registered_answer(GObject *bus, GAsyncResult *done, gpointer arg)
{
	struct tray_request *request = arg;
	struct gtk_tray *tray = request->tray;
	GError *error = NULL;
	GVariant *reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(bus), done, &error);
	if (!tray->closing && request->generation == tray->generation) {
		tray->registered = reply != NULL;
		if (tray->registered) {
			info("gtk: system tray item registered\n");
			query_host(tray);
		}
		else if (error) {
			warning("gtk: system tray item registration failed (%s)\n", error->message);
		}
	}
	g_clear_pointer(&reply, g_variant_unref);
	g_clear_error(&error);
	--tray->pending;
	g_free(request);
}


static void host_changed(GDBusConnection *bus, const gchar *sender, const gchar *path,
			 const gchar *iface, const gchar *signal, GVariant *params, gpointer arg)
{
	struct gtk_tray *tray = arg;
	(void)bus; (void)path; (void)iface; (void)params;
	if (tray->closing || g_strcmp0(sender, tray->owner) || !tray->registered)
		return;
	if (!strcmp(signal, "StatusNotifierHostUnregistered"))
		set_ready(tray, FALSE);
	else if (strcmp(signal, "StatusNotifierHostRegistered"))
		return;
	++tray->host_revision;
	query_host(tray);
}


static void drop_watcher(struct gtk_tray *tray)
{
	if (tray->signals) {
		g_dbus_connection_signal_unsubscribe(tray->bus, tray->signals);
		tray->signals = 0;
	}
	++tray->generation;
	tray->registered = FALSE;
	g_clear_pointer(&tray->owner, g_free);
	g_clear_pointer(&tray->token, g_free);
}


static void watcher_appeared(GDBusConnection *bus, const gchar *name,
			     const gchar *owner, gpointer arg)
{
	struct gtk_tray *tray = arg;
	(void)name;
	drop_watcher(tray);
	set_ready(tray, FALSE);
	tray->owner = g_strdup(owner);
	tray->signals = g_dbus_connection_signal_subscribe(bus, owner, WATCHER_IFACE,
		NULL, WATCHER_PATH, NULL, G_DBUS_SIGNAL_FLAGS_NONE, host_changed, tray, NULL);
	watcher_call(tray, WATCHER_IFACE, "RegisterStatusNotifierItem",
		g_variant_new("(s)", ITEM_PATH), G_VARIANT_TYPE_UNIT, registered_answer);
}


static void watcher_vanished(GDBusConnection *bus, const gchar *name, gpointer arg)
{
	struct gtk_tray *tray = arg;
	(void)bus; (void)name;
	drop_watcher(tray);
	set_ready(tray, FALSE);
}


gboolean gtk_tray_is_available(const struct gtk_tray *tray)
{
	return tray && tray->ready;
}


struct gtk_tray *gtk_tray_start(GDBusConnection *bus, gtk_tray_available_h *available,
			       gtk_tray_activate_h *activate, gpointer arg)
{
	struct gtk_tray *tray;
	GError *error = NULL;
	if (!bus)
		return NULL;
	tray = g_new0(struct gtk_tray, 1);
	tray->bus = g_object_ref(bus);
	tray->introspection = g_dbus_node_info_new_for_xml(xml, NULL);
	tray->pixmap = tray_pixmap();
	tray->cancel = g_cancellable_new();
	tray->available = available;
	tray->activate = activate;
	tray->arg = arg;
	tray->object = g_dbus_connection_register_object(bus, ITEM_PATH,
		tray->introspection->interfaces[0], &item_vtable, tray, NULL, &error);
	if (!tray->object) {
		warning("gtk: could not expose the system tray item (%s)\n", error->message);
		g_error_free(error);
		gtk_tray_stop(tray);
		return NULL;
	}
	tray->watch = g_bus_watch_name_on_connection(bus, WATCHER_IFACE,
		G_BUS_NAME_WATCHER_FLAGS_NONE, watcher_appeared, watcher_vanished, tray, NULL);
	return tray;
}


void gtk_tray_stop(struct gtk_tray *tray)
{
	if (!tray)
		return;
	tray->closing = TRUE;
	if (tray->watch)
		g_bus_unwatch_name(tray->watch);
	drop_watcher(tray);
	if (tray->object)
		g_dbus_connection_unregister_object(tray->bus, tray->object);
	/* The GTK loop has already stopped. Drain cancelled completions before
	 * allowing this module's callbacks or memory to be unloaded. */
	g_cancellable_cancel(tray->cancel);
	while (tray->pending)
		g_main_context_iteration(NULL, TRUE);
	g_object_unref(tray->cancel);
	g_variant_unref(tray->pixmap);
	g_dbus_node_info_unref(tray->introspection);
	g_object_unref(tray->bus);
	g_free(tray);
}
