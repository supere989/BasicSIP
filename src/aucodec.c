/**
 * @file aucodec.c Audio Codec
 *
 * Copyright (C) 2010 Alfred E. Heggestad
 */

#include <re.h>
#include <baresip.h>
#include "core.h"


static bool basicsip_codecs;


/** Enable the standalone BasicSIP executable's fixed audio policy. */
void aucodec_enable_basicsip(void)
{
	basicsip_codecs = true;
}


bool aucodec_basicsip_enabled(void)
{
	return basicsip_codecs;
}


static unsigned basicsip_codec_rank(const struct aucodec *ac)
{
	if (!ac->name || ac->crate != ac->srate || ac->ch != ac->pch)
		return 0;
	if (ac->srate == 48000 && ac->ch == 2 && !str_casecmp(ac->name, "opus"))
		return 3;
	if (ac->srate != 8000 || ac->ch != 1)
		return 0;
	if (!str_casecmp(ac->name, "PCMU"))
		return 2;
	if (!str_casecmp(ac->name, "PCMA"))
		return 1;
	return 0;
}


static bool basicsip_codec_precedes(struct le *first, struct le *second,
				    void *arg)
{
	(void)arg;
	return basicsip_codec_rank(first->data) >= basicsip_codec_rank(second->data);
}


/**
 * Register an Audio Codec
 *
 * @param aucodecl List of audio-codecs
 * @param ac       Audio Codec object
 */
void aucodec_register(struct list *aucodecl, struct aucodec *ac)
{
	if (!aucodecl || !ac)
		return;

	if (basicsip_codecs) {
		if (!basicsip_codec_rank(ac)) {
			info("aucodec: excluded %s from BasicSIP's codec policy\n", ac->name);
			return;
		}
		if (aucodec_find(aucodecl, ac->name, ac->srate, ac->ch)) {
			debug("aucodec: BasicSIP skipped duplicate codec %s\n", ac->name);
			return;
		}
		list_insert_sorted(aucodecl, basicsip_codec_precedes, NULL,
				   &ac->le, ac);
	}
	else {
		list_append(aucodecl, &ac->le, ac);
	}
	info("aucodec: %s/%u/%u\n", ac->name, ac->srate, ac->ch);
}


/**
 * Unregister an Audio Codec
 *
 * @param ac Audio Codec object
 */
void aucodec_unregister(struct aucodec *ac)
{
	if (!ac)
		return;

	list_unlink(&ac->le);
}


/**
 * Find an Audio Codec
 *
 * @param aucodecl List of audio-codecs
 * @param name     Audio codec name
 * @param srate    Audio codec sampling rate
 * @param ch       Audio codec number of channels
 *
 * @return Matching audio codec if found, NULL if not found
 */
const struct aucodec *aucodec_find(const struct list *aucodecl,
				   const char *name, uint32_t srate,
				   uint8_t ch)
{
	struct le *le;

	for (le=list_head(aucodecl); le; le=le->next) {

		struct aucodec *ac = le->data;

		if (name && 0 != str_casecmp(name, ac->name))
			continue;

		if (srate && srate != ac->srate)
			continue;

		if (ch && ch != ac->ch)
			continue;

		return ac;
	}

	return NULL;
}


int aucodec_print(struct re_printf *pf, const struct aucodec *ac)
{
	if (!ac)
		return 0;

	return re_hprintf(pf, "%s %uHz/%dch",
			  ac->name, ac->srate, ac->ch);
}
