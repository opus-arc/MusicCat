"use strict";

const $ = (id) => document.getElementById(id);
const audio = $("audio");
const content = $("content");
const collator = new Intl.Collator("zh-Hans", { numeric: true });
let albums = new Map(),
  tracks = new Map(),
  etag = "",
  syncing = false;
let order = "recent",
  limit = 75,
  selected = null,
  sequence = [];
let playState = "idle",
  errorText = "",
  generation = 0;
let wantsPlay = false,
  recoverWhenReady = false,
  recovered = false;
let readySince = 0;
let resumeAt = 0;
let waitingForFile = false;

function node(tag, css, value) {
  const el = document.createElement(tag);
  if (css) el.className = css;
  if (value !== undefined) el.textContent = value;
  return el;
}

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function art(album, lazy = false) {
  if (album?.cover) {
    const img = node("img", "art");
    img.src = "/cover/" + album.id + "/" + album.cover;
    img.alt = "";
    img.loading = lazy ? "lazy" : "eager";
    img.decoding = "async";
    return img;
  }
  const box = node("span", "art placeholder");
  box.append(icon("note"));
  return box;
}

function duration(seconds) {
  const n = Math.floor(Number.isFinite(seconds) ? seconds : 0);
  return Math.floor(n / 60) + ":" + String(n % 60).padStart(2, "0");
}

function route() {
  const [, view, id] = location.hash.split("/");
  return { view: view || "albums", id };
}

function albumLink(album, css, title) {
  const a = node("a", css, title);
  a.href = "#/album/" + album.id;
  return a;
}

function playButton(label, track, ids) {
  const button = node("button", "pill");
  button.append(icon("play"), node("span", "", label));
  button.onclick = () => play(track, ids);
  return button;
}

function albumTracks(id) {
  return [...tracks.values()].filter((t) => t.album === id);
}

function feature(track) {
  const album = albums.get(track.album);
  const card = node("section", "feature");
  const sleeve = albumLink(album, "feature-art");
  sleeve.setAttribute("aria-label", album.title);
  sleeve.append(art(album));
  const copy = node("div", "feature-copy"),
    actions = node("div", "actions");
  actions.append(
    playButton(
      "试听转录",
      track,
      albumTracks(track.album).map((t) => t.id),
    ),
    albumLink(album, "text-action", "查看专辑"),
  );
  copy.append(
    node("span", "eyebrow", "最新收录"),
    node("h2", "", track.title),
    node("p", "", [track.artist || album.artist, duration(track.seconds)].filter(Boolean).join(" · ")),
    actions,
  );
  card.append(sleeve, copy);
  return card;
}

function sectionHead(title, sortable = false) {
  const row = node("div", "section-head");
  row.append(node("h2", "", title));
  if (sortable) {
    const select = node("select");
    select.setAttribute("aria-label", "排列顺序");
    [
      ["recent", "最近收录"],
      ["name", "按名称"],
    ].forEach(([v, t]) => select.add(new Option(t, v)));
    select.value = order;
    select.onchange = () => {
      order = select.value;
      limit = 75;
      render();
    };
    row.append(select);
  }
  return row;
}

function albumGrid(list) {
  const grid = node("div", "grid");
  for (const a of list) {
    const card = albumLink(a, "album-card");
    card.append(
      art(a, true),
      node("h3", "", a.title),
      node("p", "", [a.count + " 首", a.artist || a.year].filter(Boolean).join(" · ")),
    );
    grid.append(card);
  }
  return grid;
}

function markPlaying() {
  document
    .querySelectorAll(".track-row[aria-current]")
    .forEach((b) => b.removeAttribute("aria-current"));
  if (selected) {
    const btn = document.querySelector('.track-row[data-track="' + selected.id + '"]');
    if (btn) btn.setAttribute("aria-current", "true");
  }
}

function trackList(list, covers = false) {
  const area = node("div"),
    ul = node("ol", "track-list");
  const ids = list.map((t) => t.id);
  for (const t of list.slice(0, limit)) {
    const row = node("button", "track-row"),
      text = node("span", "row-text"),
      a = albums.get(t.album);
    row.dataset.track = t.id;
    row.setAttribute("aria-label", "播放 " + t.title);
    if (covers) row.append(art(a, true));
    else {
      const wrap = node("span", "row-icon");
      wrap.append(icon("play"));
      row.append(wrap);
    }
    text.append(
      node("strong", "", t.title),
      node(
        "small",
        "",
        covers
          ? [t.artist, a.title].filter(Boolean).join(" · ")
          : t.artist || t.composer || a.artist || "",
      ),
    );
    row.append(text, node("span", "length", duration(t.seconds)));
    row.onclick = () => play(t, ids);
    const li = node("li");
    li.append(row);
    ul.append(li);
  }
  area.append(ul);
  if (list.length > limit) {
    const more = node("button", "more", "显示更多曲目");
    more.onclick = () => {
      limit += 75;
      render();
    };
    area.append(more);
  }
  return area;
}

function normalized(s) {
  return (s || "").normalize("NFKD").replace(/\p{M}/gu, "").toLocaleLowerCase();
}

function render() {
  const { view, id } = route();
  const q = normalized($("search").value.trim());
  const frag = document.createDocumentFragment();
  const as = [...albums.values()],
    ts = [...tracks.values()];
  const sort = (a, b) => (order === "recent" ? b.added - a.added : collator.compare(a.title, b.title));
  $("heading").textContent =
    view === "album" && !q ? "专辑馆藏" : view === "tracks" && !q ? "全部曲目" : "转录馆藏";
  $("summary").textContent = as.length + " 张专辑 · " + ts.length.toLocaleString() + " 首 MIDI";
  for (const [tab, active] of [
    ["albums-tab", view !== "tracks"],
    ["tracks-tab", view === "tracks"],
  ]) {
    if (active) $(tab).setAttribute("aria-current", "page");
    else $(tab).removeAttribute("aria-current");
  }
  if (q) {
    const matched = as.filter((a) => normalized([a.title, a.artist].join(" ")).includes(q));
    const rank = (t) => {
      if (normalized(t.title).includes(q)) return 0;
      if (normalized([t.artist, t.composer].join(" ")).includes(q)) return 1;
      return normalized(albums.get(t.album).title).includes(q) ? 2 : 3;
    };
    const songs = ts
      .map((track) => ({ track, rank: rank(track) }))
      .filter((v) => v.rank < 3)
      .sort((a, b) => a.rank - b.rank || sort(a.track, b.track))
      .map((v) => v.track);
    if (matched.length)
      frag.append(sectionHead("专辑 · " + matched.length), albumGrid(matched.sort(sort)));
    if (songs.length) frag.append(sectionHead("曲目 · " + songs.length), trackList(songs, true));
    if (!matched.length && !songs.length) frag.append(node("p", "empty", "没有找到匹配的专辑或曲目。"));
  } else if (view === "album") {
    const back = node("a", "back");
    back.href = "#/albums";
    back.append(icon("back"), "全部专辑");
    frag.append(back);
    const album = albums.get(id);
    if (album) {
      const songs = albumTracks(id),
        head = node("div", "album-head"),
        info = node("div");
      info.append(
        node("h2", "", album.title),
        node("p", "", [album.artist, album.year, songs.length + " 首"].filter(Boolean).join(" · ")),
        playButton(
          "播放专辑",
          songs[0],
          songs.map((t) => t.id),
        ),
      );
      head.append(art(album), info);
      frag.append(head, sectionHead("专辑曲目"), trackList(songs));
    } else frag.append(node("p", "empty", "这张专辑已移出馆藏。"));
  } else if (view === "tracks") {
    frag.append(sectionHead("馆藏曲目", true), trackList(ts.sort(sort), true));
  } else if (ts.length) {
    const latest = ts.reduce((a, b) => (a.added > b.added ? a : b));
    frag.append(feature(latest), sectionHead("全部专辑", true), albumGrid(as.sort(sort)));
  } else frag.append(node("p", "empty", "馆藏里还没有转录 MIDI。"));
  content.replaceChildren(frag);
  markPlaying();
}

async function sync() {
  if (syncing) return;
  syncing = true;
  try {
    const res = await fetch("/api/library", {
      headers: etag ? { "If-None-Match": etag } : {},
      cache: "no-store",
    });
    if (res.status !== 304) {
      if (!res.ok) throw Error();
      const tag = res.headers.get("ETag");
      if (tag !== etag || !etag) {
        const data = await res.json();
        albums = new Map(data.albums.map((a) => [a.id, a]));
        tracks = new Map(data.tracks.map((t) => [t.id, t]));
        etag = tag;
        render();
      }
    }
    $("sync").className = "sync online";
    $("sync").textContent = "实时同步";
  } catch {
    $("sync").className = "sync offline";
    $("sync").textContent = "正在重连";
    if (!etag) $("summary").textContent = "暂时无法读取馆藏，正在重试。";
  } finally {
    syncing = false;
  }
}

function playerUI() {
  if (!selected) return;
  const playing = playState === "playing",
    waiting = playState === "loading" || playState === "queued";
  const labels = {
    loading: "bBpl 正在准备试听…",
    queued: "等待 bBpl 渲染…",
    playing: "bBpl 钢琴 · 播放中",
    paused: "bBpl 钢琴 · 已暂停",
    ended: "播放完毕",
    error: errorText || "播放中断，点播放重试",
  };
  $("p-status").textContent = labels[playState] || "";
  $("toggle").replaceChildren(icon(playing || waiting ? "pause" : "play"));
  $("toggle").setAttribute("aria-label", playing || waiting ? "暂停" : "播放");
  $("prev").disabled = sequence.indexOf(selected.id) <= 0;
  $("next").disabled =
    sequence.indexOf(selected.id) < 0 || sequence.indexOf(selected.id) >= sequence.length - 1;
  updateTime();
}

function updateTime() {
  if (!selected) return;
  const total = Math.max(selected.seconds, Number.isFinite(audio.duration) ? audio.duration : 0);
  $("seek").disabled = !audio.seekable.length;
  $("length").textContent = duration(total);
  $("elapsed").textContent = duration(audio.currentTime);
  $("seek").max = String(total || 1);
  $("seek").value = String(audio.currentTime || 0);
}

function beginPlayback() {
  if (!selected) return;
  const gen = generation;
  wantsPlay = true;
  playState = "loading";
  errorText = "";
  playerUI();
  if (waitingForFile) {
    readRenderState();
    return;
  }
  audio.play().catch((e) => {
    if (gen !== generation || e.name === "AbortError") return;
    if (e.name === "NotAllowedError") {
      playState = "paused";
      wantsPlay = false;
    } else {
      playState = "error";
      recoverWhenReady = wantsPlay && !recovered;
      errorText = "播放中断，点播放重试";
      readRenderState();
    }
    playerUI();
  });
}

function playPreparedFile() {
  waitingForFile = false;
  audio.src = "/listen/" + selected.id + "/" + selected.version;
  beginPlayback();
}

async function prepareFile(t, gen) {
  try {
    const response = await fetch("/prepare/" + t.id + "/" + t.version, { method: "POST" });
    const state = await response.json();
    if (gen !== generation || !waitingForFile) return;
    if (!response.ok || state.state === "error") throw Error(state.message || state.error);
    if (state.state === "ready" && wantsPlay) playPreparedFile();
  } catch (error) {
    if (gen === generation && waitingForFile) {
      waitingForFile = false;
      playState = "error";
      errorText = error.message || "无法准备试听，点播放重试";
      playerUI();
    }
  }
}

function play(t, ids) {
  if (!t) return;
  if (!tracks.has(t.id) || !albums.has(t.album)) {
    playState = "error";
    errorText = "这份转录已移出馆藏";
    wantsPlay = false;
    playerUI();
    return;
  }
  generation++;
  selected = t;
  sequence = ids;
  recovered = false;
  recoverWhenReady = false;
  readySince = 0;
  resumeAt = 0;
  $("player").hidden = false;
  document.body.classList.add("with-player");
  $("p-title").textContent = t.title;
  const a = albums.get(t.album);
  $("p-cover").replaceChildren(art(a));
  $("download").href = "/midi/" + t.id + "/" + t.version;
  if ("mediaSession" in navigator && typeof MediaMetadata !== "undefined") {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: t.title,
      artist: t.artist || a.artist,
      album: a.title,
      artwork: a.cover ? [{ src: "/cover/" + a.id + "/" + a.cover }] : [],
    });
  }
  waitingForFile = !audio.canPlayType("application/vnd.apple.mpegurl");
  if (waitingForFile) {
    // Keep phone connections short while a long piece is being prepared.
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    wantsPlay = true;
    playState = "loading";
    playerUI();
    prepareFile(t, generation);
  } else {
    audio.src = "/start/" + t.id + "/" + t.version;
    // Keep the play call inside the tap for mobile Safari.
    beginPlayback();
  }
  markPlaying();
}

function step(n) {
  if (!selected) return;
  const next = tracks.get(sequence[sequence.indexOf(selected.id) + n]);
  if (next) play(next, sequence);
}

function toggle() {
  if (!selected) return;
  if (["playing", "loading", "queued"].includes(playState)) {
    wantsPlay = false;
    recoverWhenReady = false;
    audio.pause();
    playState = "paused";
    playerUI();
  } else if (playState === "error") play(tracks.get(selected.id) || selected, sequence);
  else {
    if (audio.ended) audio.currentTime = 0;
    beginPlayback();
  }
}

async function readRenderState() {
  if (!selected || !["loading", "queued", "error"].includes(playState)) return;
  const gen = generation;
  try {
    const res = await fetch("/status/" + selected.id + "/" + selected.version, { cache: "no-store" });
    if (!res.ok) return;
    const state = await res.json();
    if (gen !== generation || !["loading", "queued", "error"].includes(playState)) return;
    if (state.state === "ready" && !readySince) readySince = Date.now();
    const staleRequest = readySince && Date.now() - readySince > 3000 && audio.readyState < 2;
    if (state.state === "ready" && waitingForFile && wantsPlay) {
      playPreparedFile();
    } else if (state.state === "error") {
      playState = "error";
      waitingForFile = false;
      errorText = state.message;
      recoverWhenReady = false;
    } else if (
      state.state === "ready" &&
      (recoverWhenReady || staleRequest) &&
      wantsPlay &&
      !recovered
    ) {
      // A mobile media request can time out during a long first render.
      recovered = true;
      recoverWhenReady = false;
      resumeAt = audio.currentTime || 0;
      audio.src = "/listen/" + selected.id + "/" + selected.version;
      audio.load();
      beginPlayback();
    } else if (playState !== "error" || (recoverWhenReady && state.state !== "cold")) {
      playState = state.state === "queued" ? "queued" : "loading";
    }
    playerUI();
  } catch {
    /* The native media element reports network errors. */
  }
}

$("search").oninput = () => {
  limit = 75;
  render();
};
window.addEventListener("hashchange", () => {
  $("search").value = "";
  limit = 75;
  render();
  window.scrollTo(0, 0);
});
// Selecting a result from a search can target the already-open album.
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href^='#/']");
  if (link && link.hash === location.hash && $("search").value) {
    $("search").value = "";
    limit = 75;
    render();
    window.scrollTo(0, 0);
  }
});
$("toggle").onclick = toggle;
$("next").onclick = () => step(1);
$("prev").onclick = () => step(-1);
$("seek").oninput = () => {
  if (audio.seekable.length) {
    const last = audio.seekable.end(audio.seekable.length - 1);
    audio.currentTime = Math.min(Number($("seek").value), last);
  }
};
$("dismiss").onclick = () => {
  generation++;
  selected = null;
  waitingForFile = false;
  sequence = [];
  wantsPlay = false;
  recoverWhenReady = false;
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  $("player").hidden = true;
  document.body.classList.remove("with-player");
  markPlaying();
};
audio.onplaying = () => {
  if (selected && !audio.paused) {
    playState = "playing";
    recoverWhenReady = false;
    playerUI();
  }
};
audio.onpause = () => {
  if (selected && playState === "playing" && !audio.ended) {
    playState = "paused";
    playerUI();
  }
};
audio.onended = () => {
  if (selected && wantsPlay && !recovered && audio.currentTime + 5 < selected.seconds) {
    playState = "error";
    errorText = "正在恢复试听…";
    recoverWhenReady = true;
    playerUI();
    readRenderState();
    return;
  }
  playState = "ended";
  playerUI();
  step(1);
};
audio.onerror = () => {
  if (selected && wantsPlay) {
    playState = "error";
    recoverWhenReady = !recovered;
    errorText = "播放中断，点播放重试";
    playerUI();
    readRenderState();
  }
};
audio.onloadedmetadata = () => {
  if (resumeAt > 0 && Number.isFinite(audio.duration)) {
    audio.currentTime = Math.min(resumeAt, audio.duration);
    resumeAt = 0;
  }
  playerUI();
};
audio.ontimeupdate = updateTime;
if ("mediaSession" in navigator) {
  for (const [action, fn] of Object.entries({
    play: beginPlayback,
    pause: () => audio.pause(),
    previoustrack: () => step(-1),
    nexttrack: () => step(1),
  })) {
    try {
      navigator.mediaSession.setActionHandler(action, fn);
    } catch {
      /* Some mobile browsers expose fewer actions. */
    }
  }
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) sync();
});
window.addEventListener("online", sync);
sync();
setInterval(() => {
  if (!document.hidden) sync();
}, 7000);
setInterval(readRenderState, 1800);
