/* Siggi als 3D-Kopf im Cockpit (TalkingHead + HeadAudio, alles lokal unter /3d/).
   Hängt sich an das bestehende Cockpit: Zustände kommen über das Ereignis "siggi-state",
   der Ton läuft über window.SIG3D.sink (Mund per HeadAudio aus dem echten Ton).
   Schlägt etwas fehl, meldet "siggi3d-fail" und das Cockpit nimmt den Bilder-Avatar. */
import * as THREE from "three";
import { TalkingHead } from "/3d/th/talkinghead.mjs";
import { HeadAudio } from "/3d/ha/headaudio.min.mjs";

const fail = e => { console.warn("3D-Avatar nicht verfügbar, Bilder-Avatar übernimmt:", e?.message || e); window.dispatchEvent(new Event("siggi3d-fail")); };

/* Neonlook: Textur bläulich tönen, Fresnel-Leuchtkante, feine Scanlinien */
const RIM = new THREE.Color(0x46d9ff);
function neon(mat, tint, rim = 1.6){
  const m = new THREE.MeshStandardMaterial({ map: mat.map || null, color: tint, roughness: .6, metalness: .05, emissive: 0x041a28,
    transparent: mat.transparent, opacity: mat.opacity, alphaTest: mat.alphaTest, side: mat.side, depthWrite: mat.depthWrite });
  m.onBeforeCompile = sh => {
    sh.uniforms.rimColor = { value: RIM }; sh.uniforms.rimK = { value: rim };
    sh.fragmentShader = "uniform vec3 rimColor; uniform float rimK;\n" + sh.fragmentShader.replace("#include <emissivemap_fragment>",
      `#include <emissivemap_fragment>
       float fr = pow(1.0 - clamp(dot(normal, normalize(vViewPosition)), 0.0, 1.0), 2.2);
       float scan = 0.82 + 0.18 * sin(gl_FragCoord.y * 1.4);
       totalEmissiveRadiance += rimColor * fr * rimK * scan;`);
  };
  return m;
}

/* Ruhewinkel an den MPFB-Referenzavatar angleichen (TalkingHead setzt Posen als absolute Rotationen),
   Mesh bleibt, Bindung wird neu berechnet. */
let REST = null;
function rebind(scene){
  if (!REST) return;
  scene.updateMatrixWorld(true);
  const bones = []; scene.traverse(o => { if (o.isBone) bones.push(o); });
  const wpos = new Map(bones.map(b => [b, b.getWorldPosition(new THREE.Vector3())]));
  for (const b of bones){
    b.parent.updateWorldMatrix(true, false);
    b.position.copy(b.parent.worldToLocal(wpos.get(b).clone()));
    if (REST[b.name]) b.quaternion.fromArray(REST[b.name]);
    b.updateWorldMatrix(false, false);
  }
  scene.updateMatrixWorld(true);
  scene.traverse(o => { if (o.isSkinnedMesh) o.skeleton.calculateInverses(); });
}
function style(gltf){
  rebind(gltf.scene);
  gltf.scene.traverse(o => {
    if (!o.isMesh) return;
    const n = (o.material?.name || o.name).toLowerCase();
    let g;
    if (n.includes("glasses")) { g = neon(o.material, 0x9feeff, 3); g.emissive.set(0x1a6f96); g.transparent = true; g.opacity = .9; }
    else if (n.includes("high-poly")) { g = neon(o.material, 0x9fdfff, .3); g.alphaTest = .5; g.transparent = false; }   // Hornhaut ausstanzen
    else if (n.includes("teeth") || n.includes("tongue")) g = neon(o.material, 0x6fb8d8, .2);
    else if (n.includes("eyelash")) g = neon(o.material, 0x03101a, .15);
    else if (n.includes("eyebrow")) g = neon(o.material, 0x0b3a55, .5);
    else if (n.includes("hair")) { g = neon(o.material, 0x2a9ad0, 2.4); g.emissive.set(0x1f6f98); g.alphaTest = .35; g.transparent = false; g.depthWrite = true; g.side = THREE.DoubleSide; }
    else if (n.includes("shirt") || n.includes("polo")) g = neon(o.material, 0x0d3a58, 1.8);
    else g = neon(o.material, 0x5ec4ee, 1.5);
    o.material = g;
  });
}

async function start(){
  const node = document.getElementById("av3d"), face = document.getElementById("face");
  if (!node || !window.WebGLRenderingContext) throw new Error("kein WebGL");
  REST = await (await fetch("/3d/mpfb_rest.json")).json();
  const head = new TalkingHead(node, {
    ttsEndpoint: null, lipsyncModules: [], cameraView: "head", cameraRotateEnable: false, cameraZoomEnable: false, cameraPanEnable: false,
    lightAmbientColor: 0x88ccff, lightAmbientIntensity: .5, lightDirectColor: 0x66ccff, lightDirectIntensity: 5, lightSpotIntensity: 0,
    avatarIdleEyeContact: .6, avatarSpeakingEyeContact: .8, modelFPS: 30
  });
  await head.showAvatar({ url: "/3d/siggi.glb", body: "M", avatarMood: "neutral", lipsyncLang: "de" }, null, style);
  head.renderer.setClearColor(0x000000, 0);
  if (head.scene.background) head.scene.background = null;
  head.setView("head", { cameraX: -.27, cameraY: 0, cameraDistance: .15 });
  // Größe immer an den Bereich anpassen (wurde der Bereich verborgen angelegt, bleibt die Zeichenfläche sonst 0×0 oder veraltet)
  const fit = () => { const c = head.renderer.domElement;
    if (node.clientWidth && (c.clientWidth !== node.clientWidth || c.clientHeight !== node.clientHeight || !(head.camera.aspect > 0))) head.onResize(); };
  new ResizeObserver(fit).observe(node);
  addEventListener("resize", fit);

  const ctx = head.audioCtx, sink = ctx.createGain(), mt = head.mtAvatar;
  const put = (key, value) => { const m = mt[key]; if (m) Object.assign(m, { newvalue: value, needsUpdate: true }); };

  // Lautstärke und Klangfarbe (Schwerpunkt des Spektrums 300 Hz … 4 kHz, Anteil über 2,5 kHz)
  const an = ctx.createAnalyser(); an.fftSize = 1024; an.smoothingTimeConstant = .3;
  const td = new Float32Array(an.fftSize), fd = new Float32Array(an.frequencyBinCount), hz = ctx.sampleRate / an.fftSize;
  function analyse(){
    an.getFloatTimeDomainData(td);
    let s = 0; for (let i = 0; i < td.length; i++) s += td[i] * td[i];
    const lvl = Math.sqrt(s / td.length);
    if (lvl <= .012) return { lvl, c: 0, h: 0 };
    an.getFloatFrequencyData(fd);
    let num = 0, den = 0, lo = 0, hi = 0;
    for (let i = Math.ceil(80 / hz); i < Math.min(fd.length, 8000 / hz); i++){
      const p = Math.pow(10, fd[i] / 10), f = i * hz;
      if (f >= 300 && f < 4000){ num += p * f; den += p; }
      if (f < 2500) lo += p; else hi += p;
    }
    return { lvl, c: den ? num / den : 0, h: hi / (lo + 1e-12) };
  }

  // a und o weit öffnen: Visem verstärken, Kiefer mitnehmen; extra = Zusatz aus Lautstärke/Klangfarbe
  const vow = { viseme_aa: 0, viseme_O: 0 };
  const setV = (key, value) => key in vow ? (vow[key] = value) : put(key, value);
  function mouth(ex){
    const aa = Math.min(1, Math.max(vow.viseme_aa * 1.3, ex.aa)), O = Math.min(1, Math.max(vow.viseme_O * 1.25, ex.O));
    put("viseme_aa", aa); put("viseme_O", O);
    put("jawOpen", Math.min(.6, Math.max(aa * .5, O * .35, ex.jaw)));
  }
  const NONE = { aa: 0, O: 0, jaw: 0 };

  let ha = null, mode;
  if (ctx.audioWorklet){
    // HeadAudio (nur in sicherem Kontext: HTTPS/localhost): sink -> Erkennung und -> kleine Verzögerung -> Lautsprecher
    await ctx.audioWorklet.addModule("/3d/ha/headworklet.min.mjs");
    ha = new HeadAudio(ctx, { visemeMinMs: 90, parameterData: { vadMode: 1 } });
    await ha.loadModel("/3d/ha/model-en-mixed.bin");
    const delay = new DelayNode(ctx, { delayTime: .08 });
    sink.connect(ha); sink.connect(delay); delay.connect(ctx.destination); delay.connect(an);
    ha.onvalue = setV;
    // Das englische Lautmodell erkennt deutsches a/o selten: laute, dunkle Vokalkerne öffnen den Mund zusätzlich
    head.opt.update = (...a) => {
      ha.update(...a);
      const r = analyse(), open = Math.min(1, (r.lvl - .035) / .14);
      const closed = (mt.viseme_PP?.applied || 0) + (mt.viseme_FF?.applied || 0) > .4;
      if (open <= 0 || r.h > .06 || closed) return mouth(NONE);
      mouth({ O: r.c < 410 ? .65 * open : 0, aa: r.c >= 410 && r.c < 700 ? .85 * open : 0, jaw: .3 * open });
    };
    let lastEnd = 0;
    ha.onended = () => { lastEnd = Date.now(); };
    ha.onstarted = () => { if (Date.now() - lastEnd > 400) head.lookAtCamera(700); };
    mode = "headaudio";
  } else {
    // Ohne Worklet (Cockpit direkt über http:9120): Mund nur aus Lautstärke und Klangfarbe
    sink.connect(an); sink.connect(ctx.destination);
    const VIS = ["viseme_aa", "viseme_O", "viseme_U", "viseme_E", "viseme_I", "viseme_SS", "viseme_PP"];
    let quiet = 0, talking = false;
    head.opt.update = () => {
      const r = analyse(), w = Object.fromEntries(VIS.map(v => [v, 0]));
      if (r.lvl > .012){
        // Schwellen aus einer Qwen-Probe (Thorsten-Stimme): Schwerpunkt-Quartile ~ 400 / 440 / 525 / 690 / 1330 Hz
        const c = r.c, open = Math.min(1, (r.lvl - .012) / .16);
        if (r.h > .06){ w.viseme_SS = .75; w.viseme_I = .25 * open; }
        else if (c < 410){ w.viseme_O = .7 * open; w.viseme_U = .35 * open; }
        else if (c < 640) w.viseme_aa = open;
        else if (c < 1000){ w.viseme_E = .85 * open; w.viseme_aa = .3 * open; }
        else { w.viseme_I = .8 * open; w.viseme_E = .3 * open; }
        if (!talking && quiet > 12) head.lookAtCamera(700);
        talking = true; quiet = 0;
      } else if (++quiet > 6) talking = false;
      for (const v of VIS) setV(v, w[v]);
      mouth(NONE);
    };
    mode = "pegel";
  }

  // Kamera folgt dem Kopf: der Körper wippt im Leerlauf, bei 10° Bildwinkel rutscht der Kopf sonst aus dem Ring
  let hb = null; head.armature.traverse(o => { if (o.name === "Head") hb = o; });
  if (hb){
    const hp = new THREE.Vector3(), cam = head.camera, tg = head.controls?.target;
    hb.getWorldPosition(hp);
    const dy = cam.position.y - hp.y;                    // Augenhöhe wie eingerichtet, waagerecht genau mittig
    const upd = head.opt.update; let nf = 0;
    head.opt.update = (...a) => {
      if (upd) upd(...a);
      if (++nf % 30 === 0) fit();
      hb.getWorldPosition(hp);
      const mx = (hp.x - cam.position.x) * .08, my = (hp.y + dy - cam.position.y) * .08;
      cam.position.x += mx; cam.position.y += my;
      if (tg){ tg.x += mx; tg.y += my; }
    };
  }

  // Zustände des Cockpits auf Blick und Mimik abbilden
  let timer = null;
  const at = (fx, fy, ms) => { const r = node.getBoundingClientRect(); head.lookAt(r.left + r.width * fx, r.top + r.height * fy, ms); };
  function onState(s){
    clearInterval(timer); timer = null;
    head.setMood(s === "listening" ? "happy" : "neutral");
    if (s === "listening"){ head.lookAtCamera(3000); timer = setInterval(() => head.lookAtCamera(2500), 2600); }
    else if (s === "thinking"){ const f = () => at(.15 + Math.random() * .15, .12, 1800); f(); timer = setInterval(f, 2300); }
    else if (s === "working"){ const f = () => at(.38 + Math.random() * .24, .9, 900); f(); timer = setInterval(f, 1400); }
    else if (s === "speaking") head.lookAtCamera(800);
  }
  window.addEventListener("siggi-state", e => onState(e.detail));
  document.addEventListener("visibilitychange", () => document.hidden ? head.stop() : head.start());

  window.SIG3D = { ready: true, ctx, sink, head, ha, mode };
  face.classList.add("av3d-on"); face.classList.remove("av3d-wait"); fit();
  window.dispatchEvent(new Event("siggi3d-ready"));
  onState(face.dataset.state || "idle");
}
start().catch(fail);
