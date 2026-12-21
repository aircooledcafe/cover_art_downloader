// Cover Art Downloader — front-end logic (vanilla JS, no frameworks).
(function () {
  "use strict";

  const PAGE_SIZE = 24;
  const $ = (id) => document.getElementById(id);

  const els = {
    form: $("search-form"),
    album: $("album"),
    artist: $("artist"),
    searchBtn: $("search-btn"),
    status: $("status"),
    resultsSection: $("results-section"),
    results: $("results"),
    resultsCount: $("results-count"),
    prev: $("prev-btn"),
    next: $("next-btn"),
    pageInfo: $("page-info"),
    artSection: $("art-section"),
    back: $("back-btn"),
    releaseInfo: $("release-info"),
    typeFilter: $("type-filter"),
    artGrid: $("art-grid"),
  };

  const state = {
    album: "",
    artist: "",
    offset: 0,
    count: 0,
    atEnd: true,
    searching: false,
    images: [],
    release: null,
    filter: "All",
  };

  // ---------- helpers ----------
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  function setStatus(msg, { loading = false, error = false } = {}) {
    els.status.className = "status" + (error ? " error" : "");
    els.status.replaceChildren();
    if (loading) els.status.append(el("span", { class: "spinner" }));
    if (msg) els.status.append(msg);
  }

  async function getJSON(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    let data;
    try { data = await res.json(); } catch (_) { data = {}; }
    if (!res.ok) throw new Error(data.error || `Request failed (HTTP ${res.status})`);
    return data;
  }

  function placeholderThumb() {
    return el("span", { "aria-hidden": "true" }, "♪");
  }

  function formatBytes(bytes) {
    if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) {
      return "";
    }
    if (bytes < 1024) return `${bytes} B`;
    const kb = bytes / 1024;
    if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
    const mb = kb / 1024;
    if (mb < 1024) return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`;
    const gb = mb / 1024;
    return `${gb < 10 ? gb.toFixed(1) : Math.round(gb)} GB`;
  }

  function sizeTitle(s) {
    const sizeText = formatBytes(s.bytes);
    return sizeText ? `Download ${s.label} (${sizeText})` : `Download ${s.label}`;
  }

  const SEARCH_CACHE_MAX = 50;
  const searchCache = new Map();

  function updatePager() {
    const pages = Math.max(1, Math.ceil(state.count / PAGE_SIZE));
    const page = Math.min(pages, Math.floor(state.offset / PAGE_SIZE) + 1);
    els.pageInfo.textContent = `Page ${page.toLocaleString()} of ${pages.toLocaleString()}`;
    els.prev.disabled = state.searching || state.offset <= 0;
    els.next.disabled = state.searching || state.atEnd || state.offset + PAGE_SIZE >= state.count;
  }

  // ---------- search ----------
  async function search(offset) {
    if (state.searching) return;
    offset = Math.max(0, offset);
    if (offset > 0 && ((offset > state.offset && state.atEnd) || offset >= state.count)) {
      updatePager();
      return;
    }

    const params = new URLSearchParams({ limit: PAGE_SIZE, offset });
    if (state.album) params.set("album", state.album);
    if (state.artist) params.set("artist", state.artist);

    const cacheKey = params.toString();
    const cached = searchCache.get(cacheKey);
    if (cached) {
      const releases = cached.releases || [];
      state.offset = offset;
      state.count = cached.count || 0;
      state.atEnd =
        state.offset + PAGE_SIZE >= state.count ||
        releases.length < PAGE_SIZE;
      showView("results");
      renderResults(releases);
      setStatus("");
      updatePager();
      return;
    }

    state.searching = true;
    els.searchBtn.disabled = true;
    els.prev.disabled = true;
    els.next.disabled = true;
    showView("results");
    setStatus("Searching MusicBrainz…", { loading: true });
    try {
      const data = await getJSON(`/api/search?${params}`);
      if (searchCache.size >= SEARCH_CACHE_MAX) {
        searchCache.delete(searchCache.keys().next().value);
      }
      searchCache.set(cacheKey, data);

      const releases = data.releases || [];
      state.offset = offset;
      state.count = data.count || 0;
      state.atEnd =
        state.offset + PAGE_SIZE >= state.count ||
        releases.length < PAGE_SIZE;
      renderResults(releases);
      setStatus("");
    } catch (err) {
      els.resultsSection.hidden = true;
      setStatus(err.message, { error: true });
    } finally {
      state.searching = false;
      els.searchBtn.disabled = false;
      updatePager();
    }
  }

  // Aborts outstanding art-type lookups when the results list is replaced.
  let artTypesController = null;

  async function loadArtTypes(release, item, row, onSettled) {
    const signal = artTypesController.signal;
    const mbid = release.id;
    try {
      const res = await fetch(`/api/release/${encodeURIComponent(mbid)}/art-types`, {
        headers: { Accept: "application/json" },
        signal,
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Lookup failed");

      row.classList.remove("loading");
      if (!data.has_art) {
        item.remove();
        return;
      }
      row.replaceChildren(
        el("span", { class: "art-label" }, `${data.image_count} image${data.image_count === 1 ? "" : "s"}:`),
        ...data.types.map((t) => {
          const maxSize = formatBytes(t.max_bytes);
          const children = [
            t.type,
            t.count > 1 ? el("span", { class: "art-count" }, `×${t.count}`) : null,
            maxSize ? el("span", { class: "art-size" }, t.count > 1 ? `· ${maxSize}` : maxSize) : null,
          ];
          if (t.download_url) {
            const name = [release.artist, release.title, t.type, t.download_id, t.download_label]
              .filter(Boolean)
              .join(" - ");
            const params = new URLSearchParams({ url: t.download_url, name });
            const details = [t.download_label, maxSize].filter(Boolean).join(", ");
            const title = `Download ${t.count > 1 ? "largest " : ""}${t.type}${details ? ` (${details})` : ""}`;
            return el(
              "a",
              {
                class: "art-tag",
                href: `/api/download?${params}`,
                title,
                onclick: (e) => e.stopPropagation(),
                onkeydown: (e) => {
                  if (e.key === "Enter" || e.key === " ") e.stopPropagation();
                },
              },
              ...children
            );
          }
          let title = `${t.count} ${t.type} image${t.count === 1 ? "" : "s"}`;
          if (maxSize) title += ` (${t.count > 1 ? "max " : ""}${maxSize})`;
          return el("span", { class: "art-tag", title }, ...children);
        })
      );
    } catch (err) {
      if (err.name === "AbortError") return;
      row.classList.remove("loading");
      row.replaceChildren(el("span", { class: "art-none" }, "Couldn't check artwork"));
    } finally {
      if (!signal.aborted && onSettled) onSettled();
    }
  }

  function renderResults(releases) {
    if (artTypesController) artTypesController.abort();
    artTypesController = new AbortController();
    els.results.replaceChildren();
    els.resultsSection.hidden = false;
    els.resultsCount.textContent = `(${state.count.toLocaleString()} found)`;

    if (!releases.length) {
      els.results.append(el("li", { class: "empty" }, "No releases matched your search."));
      updatePager();
      return;
    }

    let pending = releases.length;
    const handleSettled = () => {
      pending -= 1;
      if (pending <= 0 && els.results.children.length === 0) {
        els.results.append(
          el("li", { class: "empty" }, "No releases with artwork found on this page.")
        );
      }
    };

    const queue = [];

    for (const r of releases) {
      const thumb = el("div", { class: "thumb" });
      const img = el("img", { src: r.thumbnail, alt: "", loading: "lazy" });
      img.addEventListener("error", () => thumb.replaceChildren(placeholderThumb()));
      thumb.append(img);

      const tags = [
        r.primary_type,
        r.date,
        r.country,
        ...(r.formats || []),
        r.track_count ? `${r.track_count} tracks` : null,
        ...(r.labels || []).slice(0, 2),
        r.status && r.status !== "Official" ? r.status : null,
      ].filter(Boolean);

      const artRow = el("div", { class: "art-types loading" },
        el("span", { class: "spinner small" }), "Checking artwork…");

      const item = el(
        "li",
        {
          class: "result",
          tabindex: "0",
          role: "button",
          onclick: (e) => {
            if (e.target.closest("a.art-tag")) return;
            openRelease(r);
          },
          onkeydown: (e) => {
            if (e.target.closest("a.art-tag")) return;
            if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openRelease(r); }
          },
        },
        thumb,
        el(
          "div",
          { class: "result-body" },
          el("p", { class: "result-title" }, r.title,
            r.disambiguation ? el("span", { class: "muted" }, ` (${r.disambiguation})`) : null),
          el("p", { class: "result-artist muted" }, r.artist),
          el("div", { class: "meta" }, tags.map((t) => el("span", { class: "tag" }, t))),
          artRow
        ),
        r.score != null ? el("span", { class: "score", title: "Search relevance" }, `${r.score}%`) : null
      );
      els.results.append(item);
      queue.push({ release: r, item, row: artRow });
    }

    const signal = artTypesController.signal;
    let nextIdx = 0;
    const concurrency = Math.min(6, queue.length);

    async function artTypesWorker() {
      while (!signal.aborted && nextIdx < queue.length) {
        const entry = queue[nextIdx++];
        await loadArtTypes(entry.release, entry.item, entry.row, handleSettled);
      }
    }

    for (let i = 0; i < concurrency; i++) artTypesWorker();

    updatePager();
  }

  // ---------- release / artwork ----------
  // Aborts outstanding fallback size lookups when leaving or re-rendering artwork view.
  let imageSizesController = null;

  async function openRelease(releaseOrId) {
    if (imageSizesController) {
      imageSizesController.abort();
      imageSizesController = null;
    }
    const hasMeta =
      releaseOrId && typeof releaseOrId === "object" && releaseOrId.id && releaseOrId.title;
    const mbid = hasMeta ? releaseOrId.id : String(releaseOrId);

    showView("art");
    els.releaseInfo.replaceChildren();
    els.typeFilter.replaceChildren();
    els.artGrid.replaceChildren();
    setStatus("Loading artwork from the Cover Art Archive…", { loading: true });
    window.scrollTo({ top: 0, behavior: "smooth" });

    try {
      const url = `/api/release/${encodeURIComponent(mbid)}${hasMeta ? "?meta=0" : ""}`;
      const data = await getJSON(url);
      state.release = hasMeta ? releaseOrId : data.release;
      state.images = data.images;
      state.filter = "All";
      renderRelease();
      setStatus("");
    } catch (err) {
      setStatus(err.message, { error: true });
    }
  }

  function fillMissingImageSizes(items) {
    if (imageSizesController) {
      imageSizesController.abort();
      imageSizesController = null;
    }
    if (!items.length) return;

    imageSizesController = new AbortController();
    const { signal } = imageSizesController;
    let nextIdx = 0;
    const concurrency = Math.min(4, items.length);

    async function worker() {
      while (!signal.aborted && nextIdx < items.length) {
        const { sizeObj, sizeEl, link } = items[nextIdx++];
        try {
          const res = await fetch(
            `/api/image-size?${new URLSearchParams({ url: sizeObj.url })}`,
            { headers: { Accept: "application/json" }, signal }
          );
          let data;
          try { data = await res.json(); } catch (_) { data = {}; }
          sizeObj._sizeChecked = true;
          if (res.ok && typeof data.bytes === "number") {
            sizeObj.bytes = data.bytes;
            sizeEl.textContent = formatBytes(data.bytes);
            link.title = sizeTitle(sizeObj);
          }
        } catch (err) {
          if (err.name === "AbortError") return;
          sizeObj._sizeChecked = true;
        }
      }
    }

    for (let i = 0; i < concurrency; i++) worker();
  }

  function renderRelease() {
    if (imageSizesController) {
      imageSizesController.abort();
      imageSizesController = null;
    }
    const r = state.release;
    const sub = [r.date, r.country, ...(r.formats || [])].filter(Boolean).join(" · ");
    els.releaseInfo.replaceChildren(
      el("h2", {}, r.title || r.id),
      r.artist ? el("p", {}, r.artist) : null,
      sub ? el("p", { class: "muted" }, sub) : null,
      el("p", { class: "mb-link" },
        el("a", { href: `https://musicbrainz.org/release/${r.id}`, target: "_blank", rel: "noopener" },
          "View on MusicBrainz ↗"))
    );

    if (!state.images.length) {
      els.typeFilter.replaceChildren();
      els.artGrid.replaceChildren(
        el("div", { class: "empty", style: "grid-column: 1 / -1" },
          "The Cover Art Archive has no artwork for this release.")
      );
      return;
    }

    // Build type filter chips with counts.
    const counts = { All: state.images.length };
    for (const img of state.images) for (const t of img.types) counts[t] = (counts[t] || 0) + 1;
    els.typeFilter.replaceChildren(
      ...Object.entries(counts).map(([type, n]) =>
        el("button", {
          type: "button",
          class: "chip" + (state.filter === type ? " active" : ""),
          onclick: () => { state.filter = type; renderRelease(); },
        }, `${type} (${n})`)
      )
    );

    const visible = state.filter === "All"
      ? state.images
      : state.images.filter((i) => i.types.includes(state.filter));
    const missingSizes = [];
    els.artGrid.replaceChildren(...visible.map((img) => renderArtCard(img, missingSizes)));
    fillMissingImageSizes(missingSizes);
  }

  function renderArtCard(img, missingSizes) {
    const r = state.release;
    const typeLabel = img.types.join("+");
    const baseName = [r.artist, r.title, typeLabel, img.id].filter(Boolean).join(" - ");

    const downloads = img.sizes.map((s) => {
      const params = new URLSearchParams({ url: s.url, name: `${baseName} - ${s.label}` });
      const sizeEl = el("span", { class: "btn-size" }, formatBytes(s.bytes));
      const link = el(
        "a",
        {
          class: "btn" + (s.key === "original" ? "" : " alt"),
          href: `/api/download?${params}`,
          title: sizeTitle(s),
        },
        el("span", { class: "btn-label" }, s.label),
        sizeEl
      );
      if ((s.bytes === null || s.bytes === undefined) && !s._sizeChecked && missingSizes) {
        missingSizes.push({ sizeObj: s, sizeEl, link });
      }
      return link;
    });

    return el(
      "article",
      { class: "art-card" },
      el("a", { class: "preview", href: img.sizes.length ? img.sizes[img.sizes.length - 1].url : "#", target: "_blank", rel: "noopener", title: "Open original in new tab" },
        el("img", { src: img.preview, alt: `${typeLabel} artwork`, loading: "lazy" })),
      el(
        "div",
        { class: "info" },
        el("div", { class: "types" }, img.types.map((t) => el("span", { class: "tag" }, t))),
        img.comment ? el("p", { class: "comment" }, img.comment) : null,
        el("span", { class: "downloads-label" }, "Download"),
        el("div", { class: "downloads" }, downloads)
      )
    );
  }

  // ---------- view switching ----------
  function showView(view) {
    els.artSection.hidden = view !== "art";
    els.resultsSection.hidden = view !== "results" || !els.results.children.length;
  }

  // ---------- events ----------
  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (state.searching) return;
    state.album = els.album.value.trim();
    state.artist = els.artist.value.trim();
    if (!state.album && !state.artist) {
      setStatus("Enter an album and/or artist to search.", { error: true });
      return;
    }
    state.offset = 0;
    state.count = 0;
    state.atEnd = false;
    els.results.replaceChildren();
    search(0);
  });

  els.prev.addEventListener("click", () => {
    if (state.searching || state.offset <= 0) return;
    search(Math.max(0, state.offset - PAGE_SIZE));
  });
  els.next.addEventListener("click", () => {
    if (state.searching || state.atEnd || state.offset + PAGE_SIZE >= state.count) return;
    search(state.offset + PAGE_SIZE);
  });
  els.back.addEventListener("click", () => {
    if (imageSizesController) {
      imageSizesController.abort();
      imageSizesController = null;
    }
    setStatus("");
    showView("results");
  });
})();
