(() => {
  'use strict';
  // Two small reads that belong to a single film: the cast names with whether the
  // performer catalog knows them, and the exact copies merged with this film.
  // Both are scoped to one id and paginated, so opening a film never downloads the
  // whole catalog or the whole duplicate list.
  const AV = window.AdminV2;
  const { V2_API, create, getJson, responseError, safeText } = AV;

  let requestSeq = 0;

  function makeSection(title) {
    const section = create('section', 'detail-section video-reads');
    const heading = create('h3', '', title);
    heading.id = `detail-${title.toLowerCase().replace(/[^a-z]+/g, '-')}-heading`;
    section.setAttribute('aria-labelledby', heading.id);
    section.append(heading);
    return section;
  }

  function note(text) {
    return create('p', 'detail-description', text);
  }

  function castRows(payload) {
    const list = create('ul', 'video-reads-list');
    for (const entry of payload.names || []) {
      const item = create('li', 'video-reads-row');
      const name = safeText(entry.name, 'Unnamed');
      const label = create('span', `cast-name${entry.in_catalog ? '' : ' is-unknown'}`, name);
      item.append(label);
      if (entry.in_catalog) {
        item.append(create('span', 'video-reads-note', entry.aliases && entry.aliases.length
          ? `in the catalog · also known as ${entry.aliases.join(', ')}`
          : 'in the catalog'));
      } else {
        item.append(create('span', 'video-reads-note', 'not in the catalog · left as it is'));
      }
      list.append(item);
    }
    return list;
  }

  function copyRows(payload) {
    const list = create('ul', 'video-reads-list');
    for (const copy of payload.copies || []) {
      const item = create('li', 'video-reads-row');
      const link = create('a', 'text-link', safeText(copy.title, safeText(copy.id, 'Copy')));
      link.href = `#film/${encodeURIComponent(copy.id)}`;
      item.append(link);
      const bits = [copy.relationship === 'kept' ? 'kept, the other copy is hidden' : copy.relationship,
        copy.match, copy.availability].filter(Boolean);
      item.append(create('span', 'video-reads-note', bits.join(' · ')));
      list.append(item);
    }
    return list;
  }

  async function loadCast(videoId, host, mine, isCurrent) {
    try {
      const payload = await getJson(`${V2_API}/videos/${encodeURIComponent(videoId)}/cast`);
      if (mine !== requestSeq || !isCurrent()) return;
      if (!payload?.ok) throw new Error(responseError(payload, 'Could not load the cast.'));
      host.replaceChildren();
      if (!(payload.names || []).length) {
        host.append(note('This film has no cast recorded. Nothing is assigned automatically.'));
        return;
      }
      host.append(castRows(payload));
      if (payload.unknown_total) {
        host.append(note(`Names the catalog does not know stay exactly as they are: ${payload.unknown_total} of ${payload.total}. `
          + 'Correct the cast here or open the person; nothing is matched automatically.'));
      } else {
        host.append(note('Every name is in the performer catalog. Edit the cast with “Edit metadata”; the person keeps the name and its aliases.'));
      }
    } catch (error) {
      if (mine !== requestSeq || !isCurrent()) return;
      host.replaceChildren(note(`The cast could not be read: ${error.message}`));
    }
  }

  async function loadCopies(videoId, host, mine, isCurrent) {
    try {
      const payload = await getJson(`${V2_API}/videos/${encodeURIComponent(videoId)}/copies`);
      if (mine !== requestSeq || !isCurrent()) return;
      if (!payload?.ok) throw new Error(responseError(payload, 'Could not load the copies.'));
      host.replaceChildren();
      if (!(payload.copies || []).length) {
        host.append(note('No other copy of this film is recorded. This list is read from the duplicate decisions, not guessed from titles.'));
        return;
      }
      host.append(copyRows(payload));
      host.append(note('Copies appear here because they belong to this film. Hide one from its own details; nothing is merged while you look at this.'));
    } catch (error) {
      if (mine !== requestSeq || !isCurrent()) return;
      host.replaceChildren(note(`The copies could not be read: ${error.message}`));
    }
  }

  function renderVideoReads({ videoId, host, isCurrent }) {
    if (!videoId || !host) return;
    const mine = ++requestSeq;
    const cast = makeSection('Cast and names');
    const castBody = create('div', 'video-reads-body');
    castBody.append(note('Loading the cast…'));
    cast.append(castBody);
    const copies = makeSection('Copies of this film');
    const copiesBody = create('div', 'video-reads-body');
    copiesBody.append(note('Loading the copies…'));
    copies.append(copiesBody);
    host.append(cast, copies);
    const guard = typeof isCurrent === 'function' ? isCurrent : () => true;
    void loadCast(videoId, castBody, mine, guard);
    void loadCopies(videoId, copiesBody, mine, guard);
    // A detail panel can be replaced while a read is in flight; the module-level
    // sequence number makes the late answer a no-op instead of writing into the
    // panel of the film opened afterwards.
  }

  Object.assign(AV, { renderVideoReads });
})();
