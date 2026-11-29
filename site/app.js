const GROUPS = ["Banquet hall", "Wedding venue", "Event venue", "Uncategorised", "Hotel & stay", "Other"];

const state = {
  q: "",
  area: "all",
  category: "all",
  minRating: 0,
  sort: "rating",
  view: "list",
};

let map = null;
let markerLayer = null;
let mapToken = 0;
let leafletFailed = false;

const SORTERS = {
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
    if (!query) return true;
    const haystack = [venue.name, venue.address, venue.area, venue.category, venue.phone]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
  return list.sort(SORTERS[state.sort] || SORTERS.rating);
}

function filtersActive() {
  return Boolean(state.q || state.area !== "all" || state.category !== "all" || state.minRating > 0);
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
  return links.join("");
}

function cardHTML(venue) {
  const kind = groupOf(venue.category);
  const links = actionLinks(venue, false);
  return `<article class="card" data-kind="${esc(kind)}">
    <button type="button" class="card-open" data-open="${venue.id}">
      <span class="kicker"><span>${esc(venue.category || "Uncategorised")}</span><span>${esc(areaLabel(venue.area))}</span></span>
      <span class="name">${esc(venue.name)}</span>
      <span class="rating"><b>${esc(ratingText(venue))}</b><span class="star" aria-hidden="true">★</span><span class="reviews">${venue.reviews.toLocaleString("en-IN")} reviews</span></span>
      <span class="addr">${esc(venue.address || "Address not listed")}</span>
    </button>
    <div class="actions">${links || '<span class="muted">No contact listed</span>'}</div>
  </article>`;
}

function renderStats() {
  const venues = window.VENUES;
  const average = venues.reduce((sum, venue) => sum + (venue.rating || 0), 0) / venues.length;
  const phones = venues.filter((venue) => venue.phone).length;
  const areas = new Set(venues.map((venue) => venue.area)).size;
  const cells = [
    [venues.length, "places"],
    [average.toFixed(1), "average rating"],
    [phones, "with a phone"],
    [areas, "neighbourhoods"],
  ];
  document.getElementById("stats").innerHTML = cells
    .map(([value, label]) => `<div><b>${esc(value)}</b><span>${esc(label)}</span></div>`)
    .join("");
}

function featured() {
  const strong = window.VENUES.filter((venue) => venue.rating >= 4.5 && venue.reviews >= 80);
  const pool = strong.length >= 3 ? strong : window.VENUES;
  return [...pool].sort(SORTERS.rating).slice(0, 3);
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
      `<div class="pop"><strong>${esc(venue.name)}</strong><span>${esc(ratingText(venue))} ★ · ${venue.reviews.toLocaleString("en-IN")} reviews</span><button type="button" data-open="${venue.id}">Details</button></div>`,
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
  document.getElementById("sheet-rating").innerHTML = `<b>${esc(ratingText(venue))}</b> <span class="star" aria-hidden="true">★</span> <span class="reviews">${venue.reviews.toLocaleString("en-IN")} reviews</span>`;
  document.getElementById("sheet-address").textContent = venue.address || "Address not listed";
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
