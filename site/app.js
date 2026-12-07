const GROUPS = ["Banquet hall", "Wedding venue", "Event venue", "Uncategorised", "Hotel & stay", "Other"];

const state = {
  q: "",
  area: "all",
  category: "all",
  minRating: 0,
  setting: "all",
  wedding: "all",
  photos: "all",
  sort: "fit",
  view: "list",
};

let map = null;
let markerLayer = null;
let mapToken = 0;
let leafletFailed = false;

function fitScore(venue) {
  let score = 0;
  if (venue.hostsWeddings === "yes") score += 40;
  else if (venue.hostsWeddings === "likely") score += 20;
  if (venue.venueSetting === "outdoor" || venue.venueSetting === "both") score += 15;
  if (Number.isFinite(venue.rating)) score += venue.rating * 5;
  score += Math.log10((venue.reviews || 0) + 1) * 4;
  if (galleryOf(venue).length) score += 8;
  return score;
}

const SORTERS = {
  fit: (a, b) => fitScore(b) - fitScore(a) || b.reviews - a.reviews || a.name.localeCompare(b.name),
  rating: (a, b) => b.rating - a.rating || b.reviews - a.reviews || a.name.localeCompare(b.name),
  reviews: (a, b) => b.reviews - a.reviews || b.rating - a.rating || a.name.localeCompare(b.name),
  name: (a, b) => a.name.localeCompare(b.name, "en", { sensitivity: "base" }),
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function groupOf(category) {
  const label = (category || "").trim();
  if (!label) return "Uncategorised";
  if (label === "Banquet hall" || label === "Wedding venue" || label === "Event venue") return label;
  if (/event venue/i.test(label)) return "Event venue";
  if (label === "Hotel" || label === "Guest house") return "Hotel & stay";
  return "Other";
}

function areaLabel(area) {
  const value = String(area || "").trim();
  if (/^dehradun(?:,\s*uttarakhand)?$/i.test(value)) return "Dehradun";
  return value.replace(/,\s*Dehradun$/i, "").trim();
}

function ratingText(venue) {
  return Number.isFinite(venue.rating) ? venue.rating.toFixed(1) : "–";
}

function safeUrl(url) {
  if (!url) return "";
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.href;
  } catch (_) {
    return "";
  }
  return "";
}

function telHref(phone) {
  const compact = String(phone || "").replace(/[^\d+]/g, "");
  return compact ? `tel:${compact}` : "";
}

function mapLink(venue) {
  const listed = safeUrl(venue.maps);
  if (listed) return listed;
  if (Number.isFinite(venue.lat) && Number.isFinite(venue.lng)) {
    return `https://www.google.com/maps/search/?api=1&query=${venue.lat},${venue.lng}`;
  }
  return "";
}

function hostLabel(url) {
  try {
    return new URL(url).host.replace(/^www\./, "");
  } catch (_) {
    return "Website";
  }
}

function galleryOf(venue) {
  if (Array.isArray(venue.gallery) && venue.gallery.length) return venue.gallery;
  const merged = [...(venue.photos || []), ...(venue.reviewPhotos || [])];
  return [...new Set(merged.filter(Boolean))];
}

function coverOf(venue) {
  return safeUrl(venue.cover) || safeUrl(galleryOf(venue)[0]) || "";
}

function settingLabel(value) {
  const map = {
    outdoor: "Outdoor",
    indoor: "Indoor",
    both: "Indoor & outdoor",
    unknown: "Setting unknown",
  };
  return map[value] || "Setting unknown";
}

function weddingLabel(value) {
  const map = {
    yes: "Hosts weddings",
    likely: "Likely for weddings",
    unknown: "Wedding use unclear",
  };
  return map[value] || "Wedding use unclear";
}

function chargesLabel(venue) {
  const raw = String(venue.estimatedCharges || "").trim();
  if (!raw) return "Charges not listed";
  if (/not listed/i.test(raw)) return "Ask venue for quote";
  if (/price level/i.test(raw)) return raw.replace(/\s*\(.*$/, "").trim() || "Price level on Maps";
  if (/text mentions/i.test(raw)) {
    const amounts = raw.replace(/^.*?:\s*/, "").replace(/\s*\(.*$/, "").trim();
    return amounts ? `Maps mentions ${amounts}` : "Ask venue for quote";
  }
  return raw.length > 72 ? `${raw.slice(0, 70)}…` : raw;
}

function chipsHTML(venue) {
  const chips = [];
  if (venue.venueSetting && venue.venueSetting !== "unknown") {
    chips.push(`<span class="chip chip-setting" data-setting="${esc(venue.venueSetting)}">${esc(settingLabel(venue.venueSetting))}</span>`);
  }
  if (venue.hostsWeddings === "yes" || venue.hostsWeddings === "likely") {
    chips.push(`<span class="chip chip-wedding" data-wedding="${esc(venue.hostsWeddings)}">${esc(weddingLabel(venue.hostsWeddings))}</span>`);
  }
  const photos = galleryOf(venue).length;
  if (photos) chips.push(`<span class="chip chip-photos">${photos} photos</span>`);
  return chips.join("");
}

function areaCounts() {
  const counts = new Map();
  for (const venue of window.VENUES) {
    counts.set(venue.area, (counts.get(venue.area) || 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

function currentList() {
  const query = state.q;
  const list = window.VENUES.filter((venue) => {
    if (state.area !== "all" && venue.area !== state.area) return false;
    if (state.category !== "all" && groupOf(venue.category) !== state.category) return false;
    if (state.minRating && (venue.rating || 0) < state.minRating) return false;
    if (state.setting !== "all" && venue.venueSetting !== state.setting) return false;
    if (state.wedding !== "all" && venue.hostsWeddings !== state.wedding) return false;
    if (state.photos === "yes" && !galleryOf(venue).length) return false;
    if (!query) return true;
    const haystack = [
      venue.name,
      venue.address,
      venue.area,
      venue.category,
      venue.phone,
      venue.venueSetting,
      venue.hostsWeddings,
      venue.weddingSignals,
      venue.description,
      venue.estimatedCharges,
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
  return list.sort(SORTERS[state.sort] || SORTERS.fit);
}

function filtersActive() {
  return Boolean(
    state.q ||
      state.area !== "all" ||
      state.category !== "all" ||
      state.minRating > 0 ||
      state.setting !== "all" ||
      state.wedding !== "all" ||
      state.photos !== "all"
  );
}

function countLabel(list) {
  const total = window.VENUES.length;
  if (list.length === total) return `All ${total} places`;
  const noun = list.length === 1 ? "place" : "places";
  return `Showing ${list.length} ${noun} of ${total}`;
}

function actionLinks(venue, verbose) {
  const phone = telHref(venue.phone);
  const site = safeUrl(venue.website);
  const maps = mapLink(venue);
  const booking = safeUrl(venue.bookingUrl);
  const links = [];
  if (phone) {
    const label = verbose ? `Call ${esc(venue.phone)}` : "Call";
    links.push(`<a class="act act-call" href="${esc(phone)}">${label}</a>`);
  }
  if (maps) {
    links.push(`<a class="act" href="${esc(maps)}" target="_blank" rel="noopener noreferrer">${verbose ? "Google Maps" : "Map"}</a>`);
  }
  if (site) {
    links.push(`<a class="act" href="${esc(site)}" target="_blank" rel="noopener noreferrer">${verbose ? esc(hostLabel(site)) : "Website"}</a>`);
  }
  if (booking && booking !== site) {
    links.push(`<a class="act" href="${esc(booking)}" target="_blank" rel="noopener noreferrer">${verbose ? "Booking / menu" : "Book"}</a>`);
  }
  return links.join("");
}

function cardHTML(venue) {
  const kind = groupOf(venue.category);
  const links = actionLinks(venue, false);
  const cover = coverOf(venue);
  const media = cover
    ? `<span class="card-media"><img src="${esc(cover)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></span>`
    : `<span class="card-media card-media-empty" aria-hidden="true"></span>`;
  return `<article class="card" data-kind="${esc(kind)}">
    <button type="button" class="card-open" data-open="${venue.id}">
      ${media}
      <span class="card-body">
        <span class="kicker"><span>${esc(venue.category || "Uncategorised")}</span><span>${esc(areaLabel(venue.area))}</span></span>
        <span class="name">${esc(venue.name)}</span>
        <span class="chip-row">${chipsHTML(venue)}</span>
        <span class="rating"><b>${esc(ratingText(venue))}</b><span class="star" aria-hidden="true">★</span><span class="reviews">${venue.reviews.toLocaleString("en-IN")} reviews</span></span>
        <span class="charges">${esc(chargesLabel(venue))}</span>
        <span class="addr">${esc(venue.address || "Address not listed")}</span>
      </span>
    </button>
    <div class="actions">${links || '<span class="muted">No contact listed</span>'}</div>
  </article>`;
}

function renderStats() {
  const venues = window.VENUES;
  const average = venues.reduce((sum, venue) => sum + (venue.rating || 0), 0) / venues.length;
  const withPhotos = venues.filter((venue) => galleryOf(venue).length).length;
  const outdoorish = venues.filter((venue) => venue.venueSetting === "outdoor" || venue.venueSetting === "both").length;
  const cells = [
    [venues.length, "places"],
    [average.toFixed(1), "average rating"],
    [withPhotos, "with photos"],
    [outdoorish, "outdoor / both"],
  ];
  document.getElementById("stats").innerHTML = cells
    .map(([value, label]) => `<div><b>${esc(value)}</b><span>${esc(label)}</span></div>`)
    .join("");
}

function featured() {
  const strong = window.VENUES.filter((venue) => venue.rating >= 4.5 && venue.reviews >= 80);
  const pool = strong.length >= 3 ? strong : window.VENUES;
  return [...pool].sort(SORTERS.fit).slice(0, 3);
}

function renderPlate() {
  const picks = featured();
  document.getElementById("hero-plate").innerHTML = `
    <p class="plate-kicker">Start here</p>
    <h2>Three to call first</h2>
    <p class="plate-note">Rated 4.5 or above, with at least 80 Google reviews.</p>
    <ol>
      ${picks.map((venue, index) => `<li><button type="button" data-open="${venue.id}">
        <span class="rank">${String(index + 1).padStart(2, "0")}</span>
        <span>
          <strong>${esc(venue.name)}</strong>
          <em>${esc(ratingText(venue))} ★ · ${venue.reviews.toLocaleString("en-IN")} reviews · ${esc(areaLabel(venue.area))}</em>
        </span>
      </button></li>`).join("")}
    </ol>`;
}

function renderAreaNav() {
  const buttons = [`<button type="button" data-area="all" aria-pressed="true"><span>All neighbourhoods</span><span class="num">${window.VENUES.length}</span></button>`];
  for (const [area, count] of areaCounts()) {
    buttons.push(`<button type="button" data-area="${esc(area)}" aria-pressed="false"><span>${esc(areaLabel(area))}</span><span class="num">${count}</span></button>`);
  }
  document.getElementById("areas").innerHTML = buttons.join("");
}

function renderCategoryNav() {
  const counts = Object.fromEntries(GROUPS.map((group) => [group, 0]));
  for (const venue of window.VENUES) counts[groupOf(venue.category)] += 1;
  const buttons = [`<button type="button" data-cat="all" aria-pressed="true">All <span class="num">${window.VENUES.length}</span></button>`];
  for (const group of GROUPS) {
    if (!counts[group]) continue;
    buttons.push(`<button type="button" data-cat="${esc(group)}" aria-pressed="false">${esc(group)} <span class="num">${counts[group]}</span></button>`);
  }
  document.getElementById("categories").innerHTML = buttons.join("");
}

function syncPressed() {
  document.querySelectorAll("[data-area]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.area === state.area));
  });
  document.querySelectorAll("[data-cat]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.cat === state.category));
  });
  document.querySelectorAll("[data-min]").forEach((button) => {
    button.setAttribute("aria-pressed", String(Number(button.dataset.min) === state.minRating));
  });
  document.querySelectorAll("[data-setting]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.setting === state.setting));
  });
  document.querySelectorAll("[data-wedding]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.wedding === state.wedding));
  });
  document.querySelectorAll("[data-photos]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.photos === state.photos));
  });
  document.querySelectorAll("[data-view]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.view === state.view));
  });
  document.getElementById("clear").hidden = !filtersActive();
}

function loadLeaflet() {
  if (window.L) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const css = document.createElement("link");
    css.rel = "stylesheet";
    css.href = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";
    document.head.appendChild(css);
    const script = document.createElement("script");
    script.src = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";
    script.onload = () => resolve();
    script.onerror = () => reject(new Error("Leaflet failed to load"));
    document.head.appendChild(script);
  });
}

function pinIcon() {
  return window.L.divIcon({
    className: "pin",
    html: "<span></span>",
    iconSize: [14, 14],
    iconAnchor: [7, 7],
  });
}

async function ensureMap() {
  if (map || leafletFailed) return Boolean(map);
  const mount = document.getElementById("map");
  try {
    await loadLeaflet();
  } catch (_) {
    leafletFailed = true;
    mount.innerHTML = '<p class="map-fallback">The map needs a network connection. The list still works.</p>';
    return false;
  }
  map = window.L.map(mount, { scrollWheelZoom: true });
  window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    maxZoom: 18,
  }).addTo(map);
  markerLayer = window.L.layerGroup().addTo(map);
  map.setView([30.3165, 78.0322], 12);
  return true;
}

function syncMap(list) {
  if (!map || !markerLayer) return;
  markerLayer.clearLayers();
  const bounds = [];
  for (const venue of list) {
    if (!Number.isFinite(venue.lat) || !Number.isFinite(venue.lng)) continue;
    const marker = window.L.marker([venue.lat, venue.lng], { icon: pinIcon() });
    marker.bindPopup(
      `<div class="pop"><strong>${esc(venue.name)}</strong><span>${esc(ratingText(venue))} ★ · ${esc(settingLabel(venue.venueSetting))}</span><button type="button" data-open="${venue.id}">Details</button></div>`,
      { maxWidth: 240, className: "bagicha-pop" }
    );
    markerLayer.addLayer(marker);
    bounds.push([venue.lat, venue.lng]);
  }
  if (bounds.length === 1) map.setView(bounds[0], 14);
  else if (bounds.length) map.fitBounds(bounds, { padding: [36, 36], maxZoom: 14 });
  requestAnimationFrame(() => map.invalidateSize());
}

function showMap(list) {
  const token = ++mapToken;
  ensureMap().then((ready) => {
    if (!ready || token !== mapToken || state.view !== "map") return;
    syncMap(list);
  });
}

function render() {
  const list = currentList();
  document.getElementById("count").textContent = countLabel(list);
  syncPressed();

  const results = document.getElementById("results");
  const mapPanel = document.getElementById("map-panel");

  if (!list.length) {
    results.hidden = false;
    mapPanel.hidden = true;
    results.innerHTML = '<div class="empty"><p>No places match these filters.</p><button type="button" id="empty-clear">Clear filters</button></div>';
    return;
  }

  const showList = state.view === "list";
  results.hidden = !showList;
  mapPanel.hidden = showList;
  if (showList) results.innerHTML = list.map(cardHTML).join("");
  else showMap(list);
}

function resetFilters() {
  state.q = "";
  state.area = "all";
  state.category = "all";
  state.minRating = 0;
  state.setting = "all";
  state.wedding = "all";
  state.photos = "all";
  const search = document.getElementById("q");
  search.value = "";
  render();
}

function openVenue(id) {
  const venue = window.VENUES.find((item) => item.id === id);
  if (!venue) return;

  document.getElementById("sheet-cat").textContent = venue.category || "Uncategorised";
  document.getElementById("sheet-area").textContent = areaLabel(venue.area);
  document.getElementById("sheet-title").textContent = venue.name;
  document.getElementById("sheet-chips").innerHTML = chipsHTML(venue);
  document.getElementById("sheet-rating").innerHTML = `<b>${esc(ratingText(venue))}</b> <span class="star" aria-hidden="true">★</span> <span class="reviews">${venue.reviews.toLocaleString("en-IN")} reviews</span>`;
  document.getElementById("sheet-address").textContent = venue.address || "Address not listed";

  const gallery = galleryOf(venue).map(safeUrl).filter(Boolean).slice(0, 12);
  const galleryEl = document.getElementById("sheet-gallery");
  if (gallery.length) {
    galleryEl.hidden = false;
    galleryEl.innerHTML = gallery
      .map((url, index) => `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer"><img src="${esc(url)}" alt="Photo ${index + 1} of ${esc(venue.name)}" loading="lazy" decoding="async" referrerpolicy="no-referrer"></a>`)
      .join("");
  } else {
    galleryEl.hidden = true;
    galleryEl.innerHTML = "";
  }

  const desc = document.getElementById("sheet-desc");
  if (venue.description && venue.description.length > 40) {
    desc.hidden = false;
    desc.textContent = venue.description;
  } else {
    desc.hidden = true;
    desc.textContent = "";
  }

  const metaRows = [
    ["Setting", settingLabel(venue.venueSetting)],
    ["Weddings", weddingLabel(venue.hostsWeddings)],
    ["Signals", venue.weddingSignals || "—"],
    ["Charges", chargesLabel(venue)],
    ["Hours", venue.hours || "—"],
    ["Plus code", venue.plusCode || "—"],
  ];
  if (venue.attributes && venue.attributes.length) {
    metaRows.push(["Amenities", venue.attributes.slice(0, 12).join(" · ")]);
  }
  document.getElementById("sheet-meta").innerHTML = metaRows
    .map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`)
    .join("");

  document.getElementById("sheet-found").textContent = venue.area ? `Listed under ${areaLabel(venue.area)}.` : "";
  const coords = document.getElementById("sheet-coords");
  coords.textContent = Number.isFinite(venue.lat) && Number.isFinite(venue.lng)
    ? `${venue.lat.toFixed(5)}, ${venue.lng.toFixed(5)}`
    : "";
  const actions = document.getElementById("sheet-actions");
  const links = actionLinks(venue, true);
  actions.innerHTML = links || '<span class="muted">No phone, map link or website listed.</span>';
  const dialog = document.getElementById("sheet");
  if (!dialog.open) dialog.showModal();
}

function init() {
  if (!Array.isArray(window.VENUES) || !window.VENUES.length) {
    document.getElementById("results").innerHTML = '<p class="empty">The venue list didn’t load.</p>';
    return;
  }

  renderStats();
  renderPlate();
  renderAreaNav();
  renderCategoryNav();

  document.getElementById("q").addEventListener("input", (event) => {
    state.q = event.target.value.trim().toLowerCase();
    render();
  });

  document.getElementById("search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    document.getElementById("directory").scrollIntoView({ behavior: "smooth" });
  });

  document.getElementById("areas").addEventListener("click", (event) => {
    const button = event.target.closest("[data-area]");
    if (!button) return;
    state.area = button.dataset.area;
    render();
  });

  document.getElementById("categories").addEventListener("click", (event) => {
    const button = event.target.closest("[data-cat]");
    if (!button) return;
    state.category = button.dataset.cat;
    render();
  });

  document.getElementById("rating-choices").addEventListener("click", (event) => {
    const button = event.target.closest("[data-min]");
    if (!button) return;
    state.minRating = Number(button.dataset.min);
    render();
  });

  document.getElementById("setting-choices").addEventListener("click", (event) => {
    const button = event.target.closest("[data-setting]");
    if (!button) return;
    state.setting = button.dataset.setting;
    render();
  });

  document.getElementById("wedding-choices").addEventListener("click", (event) => {
    const button = event.target.closest("[data-wedding]");
    if (!button) return;
    state.wedding = button.dataset.wedding;
    render();
  });

  document.getElementById("photo-choices").addEventListener("click", (event) => {
    const button = event.target.closest("[data-photos]");
    if (!button) return;
    state.photos = button.dataset.photos;
    render();
  });

  document.getElementById("sort").addEventListener("change", (event) => {
    state.sort = event.target.value;
    render();
  });

  document.querySelector(".view-switch").addEventListener("click", (event) => {
    const button = event.target.closest("[data-view]");
    if (!button) return;
    state.view = button.dataset.view;
    render();
  });

  document.getElementById("clear").addEventListener("click", resetFilters);

  document.body.addEventListener("click", (event) => {
    if (event.target.closest("#empty-clear")) {
      resetFilters();
      return;
    }
    const opener = event.target.closest("[data-open]");
    if (!opener) return;
    const id = Number(opener.dataset.open);
    if (Number.isInteger(id)) openVenue(id);
  });

  const dialog = document.getElementById("sheet");
  document.getElementById("sheet-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });

  render();
}

init();
