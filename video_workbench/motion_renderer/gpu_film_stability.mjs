// GPU-only sampling. Every seek keeps two independently composited screenshots.
// At 24 fps, spend the full 100 ms on the first/middle/last, each second,
// scene boundaries and all repeat seeks. Shorter windows catch less delayed drift.
const check = (ok, code) => { if (!ok) throw Error(code); };

export function createGpuFilmStability(sequence) {
  check(Array.isArray(sequence) && sequence.length > 0 &&
    sequence.every(n => Number.isSafeInteger(n) && n >= 0), 'gpu_film_invalid_schedule');
  const frames = [...sequence];
  const first = frames[0], last = Math.max(...frames);
  const middle = first + Math.floor((last - first + 1) / 2);
  const seen = new Set();
  let ordinal = 0, long = 0, previousScene;
  return {
    async capture(page, frame, observation) {
      check(ordinal < frames.length && frames[ordinal] === frame, 'film_capture_frame_order');
      const scene = JSON.stringify(observation?.root_module_order);
      const anchor = !scene || scene !== previousScene || frame === middle || frame === last ||
        (frame - first) % 24 === 0 || frame !== frames[ordinal - 1] + 1 || seen.has(frame);
      const image = await page.screenshot({type: 'png', animations: 'allow'});
      if (anchor) await page.waitForTimeout(100);
      else {
        // The top document is the trusted host. Authored code only runs inside
        // opaque frames. Fall back to the full dwell if the host RAF is throttled.
        await page.evaluate(() => new Promise(resolve => {
          const timer = setTimeout(resolve, 100);
          requestAnimationFrame(() => { clearTimeout(timer); resolve(); });
        }));
      }
      const idle = await page.screenshot({type: 'png', animations: 'allow'});
      check(image.equals(idle), 'film_browser_autonomous_frame_changed');
      if (anchor) long++;
      previousScene = scene;
      seen.add(frame);
      ordinal++;
      return image;
    },
    finish() {
      check(ordinal === frames.length, 'film_capture_incomplete');
      return {
        schema: 'video.gpu-film-stability.v1', compared_frames: ordinal, screenshots: 2 * ordinal,
        full_dwell_ms: 100, full_dwell_frames: long, next_paint_frames: ordinal - long
      };
    }
  };
}
