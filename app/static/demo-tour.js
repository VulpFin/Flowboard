// SPDX-License-Identifier: AGPL-3.0-or-later
// Home-page product tour: tabbed slides, each with a few frames that play in
// sequence.  Autoplay pauses on hover/focus/offscreen and never runs when the
// visitor prefers reduced motion.  Without JavaScript the slides simply stack.
(function () {
  "use strict";
  var root = document.querySelector("[data-demo-tour]");
  if (!root) return;
  var tabs = [].slice.call(root.querySelectorAll(".demo-tab"));
  var slides = [].slice.call(root.querySelectorAll(".demo-slide"));
  var controls = root.querySelector(".demo-controls");
  var toggle = root.querySelector('[data-demo="toggle"]');
  var dotsEl = root.querySelector(".demo-dots");
  if (!tabs.length || tabs.length !== slides.length) return;

  var FRAME_MS = 3600;
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var slide = 0, frame = 0, timer = null;
  var userPaused = reduce, hovering = false, visible = true;

  function frameCount(i) { return slides[i].querySelectorAll(".demo-shot").length; }

  function render() {
    tabs.forEach(function (t, i) {
      var on = i === slide;
      t.classList.toggle("is-active", on);
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      var bar = t.querySelector(".demo-bar i");
      if (bar) bar.style.width = on ? ((frame + 1) / frameCount(i) * 100) + "%" : "0";
    });
    slides.forEach(function (s, i) {
      var on = i === slide;
      s.classList.toggle("is-active", on);
      if (!on) return;
      [].forEach.call(s.querySelectorAll(".demo-shot"), function (img, k) { img.classList.toggle("is-active", k === frame); });
      [].forEach.call(s.querySelectorAll(".demo-step"), function (st, k) { st.classList.toggle("is-active", k === frame); });
    });
    var n = frameCount(slide);
    dotsEl.innerHTML = "";
    for (var k = 0; k < n; k++) { var d = document.createElement("i"); if (k === frame) d.className = "is-active"; dotsEl.appendChild(d); }
  }

  function go(s, f) { slide = (s + tabs.length) % tabs.length; frame = f || 0; render(); }
  function next() { if (frame + 1 < frameCount(slide)) go(slide, frame + 1); else go(slide + 1, 0); }
  function prev() { if (frame > 0) go(slide, frame - 1); else { var p = (slide - 1 + tabs.length) % tabs.length; go(p, frameCount(p) - 1); } }

  function running() { return !userPaused && !hovering && visible && !document.hidden; }
  function schedule() {
    clearTimeout(timer);
    if (running()) timer = setTimeout(function () { next(); schedule(); }, FRAME_MS);
  }
  function refresh() {
    toggle.textContent = userPaused ? "Play" : "Pause";
    toggle.setAttribute("aria-pressed", userPaused ? "true" : "false");
    root.querySelector(".demo-caption") && [].forEach.call(root.querySelectorAll(".demo-caption"), function (c) { c.setAttribute("aria-live", userPaused ? "polite" : "off"); });
    schedule();
  }

  tabs.forEach(function (t, i) {
    t.addEventListener("click", function () { userPaused = true; go(i, 0); refresh(); });
    t.addEventListener("keydown", function (e) {
      var k = e.key, to = null;
      if (k === "ArrowDown" || k === "ArrowRight") to = (i + 1) % tabs.length;
      else if (k === "ArrowUp" || k === "ArrowLeft") to = (i - 1 + tabs.length) % tabs.length;
      else if (k === "Home") to = 0; else if (k === "End") to = tabs.length - 1;
      if (to === null) return;
      e.preventDefault(); userPaused = true; go(to, 0); tabs[to].focus(); refresh();
    });
  });
  root.querySelector('[data-demo="next"]').addEventListener("click", function () { userPaused = true; next(); refresh(); });
  root.querySelector('[data-demo="prev"]').addEventListener("click", function () { userPaused = true; prev(); refresh(); });
  toggle.addEventListener("click", function () { userPaused = !userPaused; refresh(); });
  root.addEventListener("mouseenter", function () { hovering = true; schedule(); });
  root.addEventListener("mouseleave", function () { hovering = false; schedule(); });
  root.addEventListener("focusin", function () { hovering = true; schedule(); });
  root.addEventListener("focusout", function () { hovering = false; schedule(); });
  document.addEventListener("visibilitychange", schedule);
  if ("IntersectionObserver" in window) {
    new IntersectionObserver(function (es) { visible = es[0].isIntersecting; schedule(); }, { threshold: 0.35 }).observe(root);
  }

  root.classList.add("is-ready");
  controls.hidden = false;
  go(0, 0);
  refresh();
})();
