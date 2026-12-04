/* Performance mode: keeps the site smooth on weak devices, such as phones with 1–2 GB of memory.
   Loaded first, in <head>. It sets window.stPerf, which every effect script reads:
     full  every effect: live background, edge blur, animated title, custom cursor, download aurora
     lite  the same page with a still picture as the background, no edge blur, a still title and
           the system cursor, so nothing keeps the processor or the graphics chip busy
   The page starts in lite when the device says it is small: 2 GB of memory or less
   (navigator.deviceMemory: Chrome, Edge, Android), a single processor core, or Data Saver.
   dark-veil.js also switches to lite when there is no WebGL2 or only slow (software) graphics.
   While the page is open, a frame watchdog switches to lite if frames come out slowly: it times
   the frames for a few seconds after loading and whenever the page scrolls.
   Add ?perf=lite or ?perf=full to the address to force a mode (for testing). */
(function () {
    'use strict';

    const root = document.documentElement;
    const forced = (/[?&]perf=(lite|full)(?:&|$)/.exec(location.search) || [])[1] || '';
    const memory = Number(navigator.deviceMemory) || 0;
    // Safari on iPhone always reports 2 cores (to hide the model), so only a single core counts.
    const cores = Number(navigator.hardwareConcurrency) || 0;
    const saveData = Boolean(navigator.connection && navigator.connection.saveData);

    const waiting = [];
    const perf = window.stPerf = {
        lite: false,
        forced,                 // '', 'lite' or 'full'
        reason: '',
        /** Run fn once the page is in lite mode: right away if it already is. */
        onLite(fn) {
            if (perf.lite) fn(perf.reason);
            else waiting.push(fn);
        },
        /** Switch the page to lite. Ignored when ?perf=full forces every effect on. */
        goLite(why) {
            if (perf.lite || forced === 'full') return;
            perf.lite = true;
            perf.reason = why || 'requested';
            root.classList.add('lite');
            // Lite before the page has been seen: style.css may also change the layout then
            // (e.g. the logo strip becomes still rows). Later, nothing may move under the reader.
            if (document.readyState === 'loading') root.classList.add('lite-start');
            waiting.splice(0).forEach(fn => {
                try { fn(perf.reason); } catch (error) { console.error(error); }
            });
        },
        /** Time the frames for the next ms milliseconds, e.g. while a new effect starts. */
        watch
    };

    if (forced === 'lite') perf.goLite('forced');
    else if (!forced) {
        if (memory && memory <= 2) perf.goLite(`${memory} GB memory`);
        else if (cores === 1) perf.goLite('1 processor core');
        else if (saveData) perf.goLite('Data Saver');
    }

    // ── Frame watchdog ──────────────────────────────────────────────────────────────────
    // The page goes lite when the typical frame takes over 36 ms (below about 28 frames a second;
    // a browser that saves battery by capping at 30 is fine) or when more than one frame in five
    // takes over 50 ms, a stutter anyone can see. Frames are judged in batches of at least 45,
    // so short scrolls add up and a single hiccup doesn't count.
    const TYPICAL_LIMIT = 36;
    const STUTTER = 50;
    const STUTTER_SHARE = 0.2;
    const BATCH = 45;
    let gaps = [];
    let last = 0;
    let until = 0;
    let running = false;

    function judge() {
        if (gaps.length < BATCH) return;
        const sorted = gaps.slice().sort((a, b) => a - b);
        const typical = sorted[sorted.length >> 1];
        const stutters = gaps.filter(gap => gap > STUTTER).length / gaps.length;
        gaps = [];
        if (typical > TYPICAL_LIMIT || stutters > STUTTER_SHARE) {
            perf.goLite(`slow frames: ${Math.round(typical)} ms typical, ${Math.round(stutters * 100)}% stutters`);
        }
    }

    function tick(now) {
        if (perf.lite || document.hidden) {
            running = false;
            last = 0;
            return;
        }
        if (last && now - last < 1000) gaps.push(now - last);
        last = now;
        if (now < until) {
            requestAnimationFrame(tick);
            return;
        }
        running = false;
        last = 0;
        judge();
    }

    function watch(ms) {
        if (perf.lite || forced || document.hidden) return;
        until = Math.max(until, performance.now() + ms);
        if (!running) {
            running = true;
            requestAnimationFrame(tick);
        }
    }

    // A few seconds after loading (the first frames are always busy), and while scrolling, where
    // lag is felt most. Frames are drawn while scrolling anyway, so timing them costs nothing.
    window.addEventListener('load', () => setTimeout(() => watch(3000), 1000));
    window.addEventListener('scroll', () => watch(300), { passive: true });
})();
