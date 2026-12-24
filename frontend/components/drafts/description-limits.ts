/**
 * Limits of the merchant description, apart from the editor that enforces
 * them. The editor module pulls in TipTap and ProseMirror (about 170 kB
 * gzipped), and the draft page loads it only when the Description tab is
 * opened; a constant exported from that module would bring all of it back
 * into the page's first load.
 */

/** Mirrors `DESCRIPTION_MAX_LENGTH` in `app/schemas/product.py`, which is the
 * authority — this copy exists only so the merchant is told before saving
 * rather than after a 422. Kept as a literal rather than fetched: a size limit
 * that arrives asynchronously cannot be enforced by the first keystroke, and a
 * client that disagrees with the server here fails safe (the server rejects).
 * If the server's limit changes, change this too; the mismatch is visible as a
 * counter that stops matching the error. */
export const DESCRIPTION_MAX_LENGTH = 64_000;
