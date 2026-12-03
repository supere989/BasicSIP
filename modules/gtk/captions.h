#ifndef GTK_CAPTIONS_H
#define GTK_CAPTIONS_H

struct audio;
struct captions_panel;

void captions_init(void);
void captions_close(void);
struct captions_panel *captions_panel_new(GtkWidget *container,
					  const struct audio *audio);
void captions_panel_established(struct captions_panel *panel);
void captions_panel_closed(struct captions_panel *panel);
void captions_panel_free(struct captions_panel *panel);

#endif
