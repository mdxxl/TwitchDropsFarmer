// Ambient game-card grid: six cells are dealt onto random free slots of the
// page's 56px background grid, inside the hero only, never over the hero copy
// or the demo, and never below the hero's bottom edge. Every few seconds one
// cell fades out and reappears on another free slot, so the pattern keeps
// moving. Hovering a cell opens a random game cover inside it.
(() => {
  const zone = document.querySelector(".hero-zone");
  const deck = document.querySelector(".hero-deck");
  if (!zone || !deck) return;

  const grid = deck.querySelector(".hero-deck-grid");
  const cells = Array.from(deck.querySelectorAll("[data-deck-cell]"));
  if (!grid || !cells.length) return;

  const hero = document.querySelector(".hero");
  if (!hero) return;

  const images = [
    "assets/game-cards/valorant.webp",
    "assets/game-cards/gta-vi.webp",
    "assets/game-cards/counter-strike.webp",
    "assets/game-cards/minecraft.webp",
    "assets/game-cards/fortnite.webp",
    "assets/game-cards/league-of-legends.webp",
    "assets/game-cards/dota-2.webp",
    "assets/game-cards/apex-legends.webp",
    "assets/game-cards/overwatch.webp",
    "assets/game-cards/rainbow-six-siege.webp",
    "assets/game-cards/rocket-league.webp",
    "assets/game-cards/dead-by-daylight.webp",
    "assets/game-cards/deadlock.webp",
    "assets/game-cards/marvel-rivals.webp",
    "assets/game-cards/gta-v.webp",
    "assets/game-cards/rust.webp",
    "assets/game-cards/escape-from-tarkov.webp",
    "assets/game-cards/warframe.webp",
    "assets/game-cards/destiny-2.webp",
    "assets/game-cards/elden-ring.webp",
    "assets/game-cards/baldurs-gate-3.webp",
    "assets/game-cards/palworld.webp",
    "assets/game-cards/helldivers-2.webp",
    "assets/game-cards/cyberpunk-2077.webp",
    "assets/game-cards/terraria.webp",
    "assets/game-cards/world-of-warcraft.webp",
    "assets/game-cards/final-fantasy-xiv.webp",
    "assets/game-cards/diablo-iv.webp",
    "assets/game-cards/path-of-exile-2.webp",
    "assets/game-cards/genshin-impact.webp",
    "assets/game-cards/honkai-star-rail.webp",
    "assets/game-cards/sea-of-thieves.webp",
    "assets/game-cards/no-mans-sky.webp",
    "assets/game-cards/pubg.webp",
    "assets/game-cards/the-finals.webp",
  ];

  const UNIT = 56; // the background grid's step
  const GAP = 24; // minimum air between two cells
  const HINT_PADS = [56, 40, 28, 16]; // how far the hint patch may reach
  const MOVE_MS = 700; // fade out / fade in when a cell relocates

  const preloaded = new Set();
  const lastImageByCell = new Map();
  let pointer = null; // pointer position in deck coordinates
  let geometry = null; // last measured layout
  let moveTimer = null;

  function preload() {
    images.forEach((src) => {
      if (preloaded.has(src)) return;
      const img = new Image();
      img.decoding = "async";
      img.src = src;
      preloaded.add(src);
    });
  }

  function pickImage(cell) {
    if (images.length < 2) return images[0];

    let index = Math.floor(Math.random() * images.length);
    while (index === lastImageByCell.get(cell)) {
      index = Math.floor(Math.random() * images.length);
    }
    lastImageByCell.set(cell, index);
    return images[index];
  }

  function intersects(a, b) {
    return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
  }

  function shuffle(list) {
    for (let i = list.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [list[i], list[j]] = [list[j], list[i]];
    }
    return list;
  }

  // The deck covers the hero only: the bottom edge is the hard limit.
  function measure() {
    const z = zone.getBoundingClientRect();
    const h = hero.getBoundingClientRect();
    const top = Math.round(h.top - z.top);
    const height = Math.round(h.height);
    const width = Math.round(z.width);

    deck.style.top = `${top}px`;
    deck.style.height = `${height}px`;
    deck.style.setProperty("--grid-y", `${-(top % UNIT)}px`);

    const shell = document.querySelector(".hero .shell");
    const shellRect = shell ? shell.getBoundingClientRect() : null;

    return {
      width,
      height,
      shell: shellRect
        ? { x: shellRect.left - z.left, y: shellRect.top - z.top - top, w: shellRect.width, h: shellRect.height }
        : null,
    };
  }

  // Every grid-aligned slot inside the hero that stays clear of the content
  // zone, with `pad` of air so the hint patch never reaches the copy or demo.
  function freeSlots(geo, cellW, cellH, pad) {
    const inset = 8;
    const keep = geo.shell
      ? [{ x: geo.shell.x - pad, y: geo.shell.y - pad, w: geo.shell.w + pad * 2, h: geo.shell.h + pad * 2 }]
      : [];

    const startX = geo.width / 2 - 28; // a background grid line, background-position: center top
    const xMax = geo.width - cellW - inset;
    const yMax = geo.height - cellH - inset;
    const slots = [];

    for (let y = 0; y <= yMax; y += UNIT) {
      for (let x = startX; x <= xMax; x += UNIT) {
        if (x < inset) continue;
        const rect = { x, y, w: cellW, h: cellH };
        if (keep.some((k) => intersects(rect, k))) continue;
        slots.push(rect);
      }
      for (let x = startX - UNIT; x >= inset; x -= UNIT) {
        const rect = { x, y, w: cellW, h: cellH };
        if (keep.some((k) => intersects(rect, k))) continue;
        slots.push(rect);
      }
    }
    return slots;
  }

  function cellRect(cell) {
    return {
      x: parseFloat(cell.style.left) || 0,
      y: parseFloat(cell.style.top) || 0,
      w: parseFloat(cell.style.width) || 0,
      h: parseFloat(cell.style.height) || 0,
    };
  }

  function place(cell, slot) {
    cell.style.left = `${slot.x}px`;
    cell.style.top = `${slot.y}px`;
    cell.style.width = `${slot.w}px`;
    cell.style.height = `${slot.h}px`;
    cell.style.setProperty("--hint-delay", `${(-Math.random() * 8).toFixed(2)}s`);
    cell.style.setProperty("--hint-dur", `${(5 + Math.random() * 3).toFixed(2)}s`);
  }

  function layout() {
    geometry = measure();
    const { width, height, shell } = geometry;

    if (window.innerWidth < 901 || height < 520 || !shell) {
      deck.classList.remove("is-on");
      return;
    }

    const sideMargin = (width - shell.w) / 2;
    const units = Math.max(1, Math.min(3, Math.floor(sideMargin / UNIT)));
    const cellW = units * UNIT;
    const cellH = Math.round((cellW * 4) / 3);

    // Prefer the widest hint patch; narrow it only if the layout is tight.
    let chosen = [];
    let pad = HINT_PADS[0];
    for (const candidate of HINT_PADS) {
      const picked = [];
      for (const slot of shuffle(freeSlots(geometry, cellW, cellH, candidate))) {
        if (picked.length === cells.length) break;
        const padded = { x: slot.x - GAP, y: slot.y - GAP, w: slot.w + GAP * 2, h: slot.h + GAP * 2 };
        if (picked.some((c) => intersects(c, padded))) continue;
        picked.push(slot);
      }
      chosen = picked;
      pad = candidate;
      if (picked.length === cells.length) break;
    }

    if (!chosen.length) {
      deck.classList.remove("is-on");
      return;
    }

    deck.classList.add("is-on");
    deck.style.setProperty("--hint-pad", `${pad}px`);
    cells.forEach((cell, i) => {
      const duplicate = i >= chosen.length;
      cell.style.display = duplicate ? "none" : "";
      cell.classList.remove("is-moving");
      if (duplicate) return;
      place(cell, chosen[i]);
    });
  }

  // Move one cell to another free slot: fade out, jump, fade back in.
  function relocate() {
    if (!geometry || !deck.classList.contains("is-on")) return;

    const idle = cells.filter(
      (cell) => cell.style.display !== "none" && !cell.classList.contains("is-moving") && !cell.matches(":hover")
    );
    if (!idle.length) return;

    const cell = idle[Math.floor(Math.random() * idle.length)];
    const current = cellRect(cell);
    const others = cells
      .filter((other) => other !== cell && other.style.display !== "none")
      .map(cellRect);

    const pad = parseFloat(deck.style.getPropertyValue("--hint-pad")) || HINT_PADS[0];
    const slots = shuffle(freeSlots(geometry, current.w, current.h, pad)).filter((slot) => {
      if (slot.x === current.x && slot.y === current.y) return false;
      const padded = { x: slot.x - GAP, y: slot.y - GAP, w: slot.w + GAP * 2, h: slot.h + GAP * 2 };
      if (others.some((o) => intersects(o, padded))) return false;
      // never reappear right under the cursor
      if (pointer && pointer.x > slot.x - 40 && pointer.x < slot.x + slot.w + 40 && pointer.y > slot.y - 40 && pointer.y < slot.y + slot.h + 40) {
        return false;
      }
      return true;
    });

    if (!slots.length) return;

    const next = slots[0];
    cell.classList.add("is-moving");
    window.setTimeout(() => {
      place(cell, next);
      cell.style.setProperty("--hint-delay", "0s");
      cell.classList.remove("is-moving");
    }, MOVE_MS);
  }

  function scheduleMove() {
    window.clearTimeout(moveTimer);
    moveTimer = window.setTimeout(() => {
      relocate();
      scheduleMove();
    }, 3200 + Math.random() * 2600);
  }

  zone.addEventListener("pointermove", (event) => {
    const r = deck.getBoundingClientRect();
    pointer = { x: event.clientX - r.left, y: event.clientY - r.top };
  });

  zone.addEventListener("pointerleave", () => {
    pointer = null;
  });

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(layout, 180);
  });

  window.addEventListener("load", layout);
  layout();
  scheduleMove();

  cells.forEach((cell) => {
    const img = cell.querySelector("img");
    if (!img) return;

    cell.addEventListener("mouseenter", () => {
      img.src = pickImage(cell);
    });
  });

  if ("requestIdleCallback" in window) {
    window.requestIdleCallback(preload, { timeout: 3000 });
  } else {
    window.setTimeout(preload, 1200);
  }
})();
