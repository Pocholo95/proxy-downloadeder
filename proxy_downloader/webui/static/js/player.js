// Full screen for the videos of the preview dialog on a phone.
import { icon, onAct } from "./core.js";

// Only where it's needed and possible: a desktop's own button works fine, and
// an iPhone only has its own player.
export const ownFullscreen = matchMedia("(pointer: coarse)").matches && document.fullscreenEnabled;

// Going full screen turns the phone: the page behind gets another width, is
// shorter for a while and ends up scrolled elsewhere. Puts back whatever was
// scrolled (the page, a dialog under this one) once it has its width again.
function keepScroll(dlg) {
  const spots = [document.scrollingElement, ...document.querySelectorAll("dialog[open]")]
    .filter((el) => el !== dlg).map((el) => [el, el.scrollTop]);
  const width = innerWidth;
  let until = 0;
  const settle = () => {
    if (!dlg.isConnected || document.fullscreenElement || performance.now() > until) { until = 0; return; }
    if (innerWidth === width) for (const [el, top] of spots) if (Math.abs(el.scrollTop - top) > 1) el.scrollTo({ top, behavior: "instant" });
    requestAnimationFrame(settle);
  };
  // For a moment, since the turn and the browser's bar take a few steps.
  const restore = () => {
    if (document.fullscreenElement) return;
    const idle = !until;
    until = performance.now() + 1200;
    if (idle) settle();
  };
  document.addEventListener("fullscreenchange", restore);
  addEventListener("resize", restore);
  dlg.addEventListener("webkitendfullscreen", restore, true); // iPhone; it doesn't bubble
  dlg.addEventListener("close", () => {
    document.removeEventListener("fullscreenchange", restore);
    removeEventListener("resize", restore);
  });
}

// `box` holds the <video> and goes full screen instead of it, so its controls
// can be kept inside what's really visible: with the browser's bar still on
// screen, the player's own full screen leaves the timeline out of reach.
export function setupPlayer(dlg, box) {
  keepScroll(dlg);
  if (!ownFullscreen) return;
  const seen = window.visualViewport;
  let timer = 0;
  const fit = () => {
    box.style.setProperty("--seen-top", `${seen.offsetTop}px`);
    box.style.setProperty("--seen-height", `${seen.height}px`);
  };
  const wake = () => {
    box.classList.remove("idle");
    clearTimeout(timer);
    timer = setTimeout(() => box.classList.toggle("idle", document.fullscreenElement === box), 3000);
  };
  const changed = () => {
    const btn = box.querySelector("[data-act=full]");
    const on = document.fullscreenElement === box;
    if (btn) {
      btn.innerHTML = String(icon(on ? "shrink" : "expand"));
      btn.setAttribute("aria-label", on ? "Salir de pantalla completa" : "Pantalla completa");
    }
    fit();
    wake();
  };
  onAct(box, {
    async full() {
      if (document.fullscreenElement) { document.exitFullscreen(); return; }
      const video = box.querySelector("video");
      try {
        await box.requestFullscreen({ navigationUI: "hide" });
        // What the player's own button does. Not every phone lets a page do it.
        if (video.videoWidth > video.videoHeight) await screen.orientation.lock("landscape");
      } catch { /* stays as the phone is held */ }
    },
  });
  box.addEventListener("pointerdown", wake);
  box.addEventListener("loadstart", changed, true); // another video of the list
  document.addEventListener("fullscreenchange", changed);
  seen.addEventListener("resize", fit);
  seen.addEventListener("scroll", fit);
  dlg.addEventListener("close", () => {
    clearTimeout(timer);
    document.removeEventListener("fullscreenchange", changed);
    seen.removeEventListener("resize", fit);
    seen.removeEventListener("scroll", fit);
  });
}
