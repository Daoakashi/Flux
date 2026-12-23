/* Interface web de Flux : servie par le serveur FluxLite du PC (https://<adresse du PC>:<port>/).
 *
 * Même compte Flux, mêmes caméras et mêmes droits que l'application FluxLite 2 (Flux 0.16).
 *
 * Connexion : le compte est sur le serveur Flux (Flux Central). Ce navigateur se crée une clé ECDSA non exportable,
 * obtient du serveur un laissez-passer lié à cette clé, puis ouvre une session sur le PC en signant un défi. Le PC
 * vérifie tout lui-même et applique les droits donnés par le propriétaire. Aucune bibliothèque externe ; seuls le
 * compte et le laissez-passer passent par le serveur Flux, jamais les images.
 */
"use strict";
(() => {
  const VERSION_WEB = "3.0";
  const API = "api/v1/";
  const NOMS_NIVEAUX = { alerte: "Alerte", action: "Action", video: "Vidéo" };
  const FEEDBACK_MAIL = "dms.security.list@gmail.com";
  const FEEDBACK_GITHUB = "https://github.com/Daoakashi/Flux/issues/new";

  const etat = {
    info: null, compte: null, vue: "cameras", camera: null,
    serveurs: [],          // [{id, local, url, nom, jeton, affiche, cameras, compte, pilotage, erreur, en_ligne}]
    nonLues: 0, minuteurs: [], ecoute: 0, journal: [], filtreCamera: "", finJournal: false, pilotageSrv: "ici",
  };

  // --- petits outils -------------------------------------------------------------------------------------------
  const $ = (sel, racine = document) => racine.querySelector(sel);

  function el(tag, attrs, ...enfants) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k === "style") n.style.cssText = v;  // par le CSSOM : permis par la politique de sécurité (CSP)
      else if (k === "texte") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (k in n && typeof v !== "string") n[k] = v;
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const e of enfants.flat()) if (e !== null && e !== undefined && e !== false) n.append(e);
    return n;
  }

  const ICONES = {
    camera: '<path d="M3 8a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="m16 10 5-3v10l-5-3"/>',
    alerte: '<path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
    pilotage: '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
    compte: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    retour: '<path d="m15 18-6-6 6-6"/>',
    plein: '<path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M3 16v3a2 2 0 0 0 2 2h3M16 21h3a2 2 0 0 0 2-2v-3"/>',
    sortie: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
    hors: '<path d="m2 2 20 20M10.4 6H14a2 2 0 0 1 2 2v3.6M16 16a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h1"/><path d="m16 10 5-3v10"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21"/>',
    cloche: '<path d="M6 8a6 6 0 1 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/><path d="M2 8c0-2.2.7-4.3 2-6M22 8a10 10 0 0 0-2-6"/>',
    video: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.5" fill="currentColor"/>',
    cadenas: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    serveur: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    message: '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20.5l1.4-5A8 8 0 1 1 21 12z"/><path d="M8.5 11h7M8.5 14h4"/>',
    lien: '<path d="M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1.2 1.2"/><path d="M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1.2-1.2"/>',
  };
  function ic(nom) {
    const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.setAttribute("viewBox", "0 0 24 24");
    s.setAttribute("class", "ic");
    s.setAttribute("aria-hidden", "true");
    s.innerHTML = ICONES[nom] || "";  // chaînes fixes de ce fichier, jamais de données reçues
    return s;
  }

  function inter(actif, surChange, { desactive = false, libelle = "" } = {}) {
    const b = el("button", { class: "inter", type: "button", role: "switch", "aria-checked": String(!!actif),
      "aria-label": libelle, disabled: desactive });
    b.addEventListener("click", async () => {
      const nouveau = b.getAttribute("aria-checked") !== "true";
      b.disabled = true;
      b.setAttribute("aria-checked", String(nouveau));
      try { await surChange(nouveau); } catch (e) { b.setAttribute("aria-checked", String(!nouveau)); toast(e.message, "", "erreur"); }
      finally { b.disabled = desactive; }
    });
    return b;
  }

  const fmtDate = new Intl.DateTimeFormat("fr-BE", { dateStyle: "medium", timeStyle: "short" });
  const fmtHeure = new Intl.DateTimeFormat("fr-BE", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const fmtJour = new Intl.DateTimeFormat("fr-BE", { weekday: "short", day: "numeric", month: "short" });
  function date(t) { return t ? fmtDate.format(new Date(t * 1000)) : "—"; }
  function quand(t) {
    const d = new Date(t * 1000), maintenant = new Date();
    const s = Math.round((maintenant - d) / 1000);
    if (s < 60) return "à l'instant";
    if (s < 3600) return `il y a ${Math.floor(s / 60)} min`;
    if (d.toDateString() === maintenant.toDateString()) return fmtHeure.format(d).slice(0, 5);
    return `${fmtJour.format(d)} ${fmtHeure.format(d).slice(0, 5)}`;
  }

  function appareil() {
    const ua = navigator.userAgent;
    const nav = /Edg\//.test(ua) ? "Edge" : /OPR\//.test(ua) ? "Opera" : /Firefox\//.test(ua) ? "Firefox"
      : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "Navigateur";
    const sys = /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iOS" : /Windows/.test(ua) ? "Windows"
      : /Mac OS X/.test(ua) ? "macOS" : /Linux/.test(ua) ? "Linux" : "";
    return `Navigateur ${nav}${sys ? " · " + sys : ""}`;
  }

  const stock = {  // stockage du navigateur : peut être indisponible (navigation privée) sans rien casser
    lire(cle, defaut) { try { const v = localStorage.getItem(cle); return v === null ? defaut : JSON.parse(v); } catch { return defaut; } },
    ecrire(cle, v) { try { localStorage.setItem(cle, JSON.stringify(v)); } catch { /* ignoré */ } },
  };

  // --- échanges avec le PC Flux ------------------------------------------------------------------------------------
  class ErreurApi extends Error {
    constructor(message, code, donnees) { super(message); this.code = code; this.donnees = donnees || {}; }
  }

  // Un seul PC : celui qui sert cette page. Session « Bearer » ouverte avec un laissez-passer du serveur Flux.
  const ICI = { id: "ici", local: true, url: "", nom: "", affiche: true, cameras: [], en_ligne: true, jeton: null };
  const srvIci = () => ICI;
  const srvPar = (id) => (id === ICI.id ? ICI : null);
  const affiches = () => [ICI];
  const plusieurs = () => false;

  function base() { return API; }

  function entetes(_srv, json) {
    const e = ICI.jeton ? { Authorization: `Bearer ${ICI.jeton}` } : {};
    if (json) e["Content-Type"] = "application/json";
    return e;
  }

  async function api(chemin, { methode = "GET", corps, sansJeton = false, deuxieme = false } = {}) {
    const h = sansJeton ? {} : entetes(null, false);
    if (corps !== undefined) h["Content-Type"] = "application/json";
    let r;
    try {
      r = await fetch(API + chemin, { method: methode, headers: h, cache: "no-store", credentials: "omit",
        body: corps !== undefined ? JSON.stringify(corps) : undefined });
    } catch {
      throw new ErreurApi("Le PC Flux ne répond pas. Vérifiez qu'il est allumé et sur le même réseau.", 0);
    }
    let d = null;
    try { d = await r.json(); } catch { /* réponse vide */ }
    if (r.status === 401 && !sansJeton && etat.compte) {
      // session de ce PC expirée : nouveau laissez-passer, une seule fois, puis on rejoue la requête
      if (!deuxieme && await renouvelerSession()) return api(chemin, { methode, corps, deuxieme: true });
      sessionPerdue(d && d.erreur);
    }
    if (!r.ok) throw new ErreurApi(d && d.erreur || `Erreur ${r.status}`, r.status, d);
    return d;
  }

  // Images : le navigateur ne peut pas ajouter le jeton à une balise <img>, on passe par fetch
  async function urlImage(_srv, chemin, deuxieme = false) {
    const r = await fetch(API + chemin, { headers: entetes(), credentials: "omit", cache: "no-store" });
    if (r.status === 401 && !deuxieme && await renouvelerSession()) return urlImage(_srv, chemin, true);
    if (!r.ok) throw new Error(String(r.status));
    return URL.createObjectURL(await r.blob());
  }

  // Vidéo en direct (MJPEG) : lecture du flux avec le jeton et découpage des images JPEG
  function lireDirectDistant(srv, chemin, img, surErreur) {
    const ctrl = new AbortController();
    const SEP = new TextEncoder().encode("\r\n\r\n");
    const chercher = (t, motif, depuis = 0) => {
      outer: for (let i = depuis; i <= t.length - motif.length; i++) {
        for (let j = 0; j < motif.length; j++) if (t[i + j] !== motif[j]) continue outer;
        return i;
      }
      return -1;
    };
    (async () => {
      let precedente = null;
      try {
        const r = await fetch(base(srv) + chemin, { headers: entetes(srv), credentials: "omit", signal: ctrl.signal });
        if (!r.ok || !r.body) throw new Error(String(r.status));
        const lecteur = r.body.getReader();
        let tampon = new Uint8Array(0);
        for (;;) {
          const { value, done } = await lecteur.read();
          if (done) break;
          const t = new Uint8Array(tampon.length + value.length);
          t.set(tampon); t.set(value, tampon.length); tampon = t;
          for (;;) {
            const fin = chercher(tampon, SEP);
            if (fin < 0) break;
            const entete = new TextDecoder().decode(tampon.subarray(0, fin));
            const m = /Content-Length:\s*(\d+)/i.exec(entete);
            if (!m) { tampon = tampon.subarray(fin + 4); continue; }
            const n = Number(m[1]);
            if (tampon.length < fin + 4 + n) break;
            const url = URL.createObjectURL(new Blob([tampon.slice(fin + 4, fin + 4 + n)], { type: "image/jpeg" }));
            img.src = url;
            if (precedente) URL.revokeObjectURL(precedente);
            precedente = url;
            tampon = tampon.slice(fin + 4 + n);
          }
        }
      } catch (e) {
        if (e.name !== "AbortError") surErreur();
      }
    })();
    return () => ctrl.abort();
  }

  // --- notifications à l'écran ----------------------------------------------------------------------------------
  function toast(titre, texte = "", genre = "", surClic = null) {
    const t = el("div", { class: `toast ${genre}`, role: genre === "erreur" ? "alert" : "status" },
      el("div", {}, el("b", { texte: titre }), texte ? el("span", { texte }) : null));
    const fermer = () => t.remove();
    t.addEventListener("click", () => { fermer(); if (surClic) surClic(); });
    const zone = $("#toasts");
    zone.append(t);
    while (zone.children.length > 4) zone.firstChild.remove();
    setTimeout(fermer, genre === "alerte" ? 9000 : 5000);
  }

  function fenetre(contenu, surFermer = null) {
    const voile = el("div", { class: "voile" });
    const fermer = () => { voile.remove(); document.removeEventListener("keydown", touche); if (surFermer) surFermer(); };
    const touche = (e) => { if (e.key === "Escape") fermer(); };
    voile.addEventListener("click", (e) => { if (e.target === voile) fermer(); });
    voile.append(contenu);
    document.body.append(voile);
    document.addEventListener("keydown", touche);
    return fermer;
  }

  function confirmer(titre, texte, libelle, { danger = false, champMdp = false } = {}) {
    return new Promise((resolve) => {
      let valeur = null;
      const mdp = champMdp ? el("input", { type: "password", autocomplete: "current-password", required: true }) : null;
      const ok = el("button", { class: `btn ${danger ? "danger" : "principal"}`, type: "submit", texte: libelle });
      const form = el("form", { class: "fenetre", role: "dialog", "aria-modal": "true",
        onsubmit: (e) => { e.preventDefault(); valeur = champMdp ? mdp.value : true; fermer(); } },
        el("h3", { texte: titre }), el("p", { texte }),
        mdp ? el("div", { class: "champ" }, el("label", { texte: "Mot de passe" }), mdp) : null,
        el("div", { class: "boutons" },
          el("button", { class: "btn fantome", type: "button", texte: "Annuler", onclick: () => fermer() }), ok));
      const fermer = fenetre(form, () => resolve(valeur));
      (mdp || ok).focus();
    });
  }

  // --- Feedback (dans chaque programme Flux) ------------------------------------------------------------------------
  function feedback() {
    const contexte = `Programme : interface web de Flux ${VERSION_WEB}\nFlux (PC) : ${etat.info?.version_flux || "?"}\n`
      + `Navigateur : ${appareil()}\nÉcran : ${innerWidth}×${innerHeight}\n`;
    const sujet = el("select", { "aria-label": "Type de retour" },
      ["Idée ou suggestion", "Problème (bug)", "Question", "Autre"].map((t) => el("option", { value: t, texte: t })));
    const texte = el("textarea", { rows: 6, placeholder: "Décrivez votre idée ou le problème rencontré…", maxlength: 4000,
      style: "width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--trait);background:var(--panneau);font:inherit;resize:vertical" });
    const corps = () => `${texte.value.trim()}\n\n---\n${contexte}`;
    const fermer = fenetre(el("div", { class: "fenetre", role: "dialog", "aria-modal": "true", style: "max-width:520px" },
      el("h3", { texte: "Feedback" }),
      el("p", { texte: "Une idée, un problème, une question ? Votre message aide à améliorer Flux. N'y mettez ni mot de passe ni image des caméras." }),
      el("div", { class: "champ" }, el("label", { texte: "Sujet" }), sujet),
      el("div", { class: "champ" }, el("label", { texte: "Message" }), texte),
      el("div", { class: "boutons" },
        el("button", { class: "btn fantome", type: "button", texte: "Annuler", onclick: () => fermer() }),
        el("a", { class: "btn", target: "_blank", rel: "noopener", onclick: (e) => {
          e.currentTarget.href = `${FEEDBACK_GITHUB}?title=${encodeURIComponent(`[${sujet.value}] `)}&body=${encodeURIComponent(corps())}`;
          setTimeout(fermer, 100);
        } }, ic("lien"), "Signaler sur GitHub"),
        el("a", { class: "btn principal", onclick: (e) => {
          e.currentTarget.href = `mailto:${FEEDBACK_MAIL}?subject=${encodeURIComponent(`Flux web · ${sujet.value}`)}&body=${encodeURIComponent(corps())}`;
          setTimeout(fermer, 100);
        } }, ic("message"), "Envoyer par mail"))));
    texte.focus();
  }

  // --- minuteurs de la vue courante -----------------------------------------------------------------------------
  const arrets = [];
  function repeter(fn, ms) {
    const id = setInterval(() => { if (!document.hidden) fn(); }, ms);
    etat.minuteurs.push(id);
  }
  function arreterMinuteurs() {
    etat.minuteurs.forEach(clearInterval);
    etat.minuteurs = [];
    arrets.splice(0).forEach((f) => f());
    // ferme les vidéos en direct : le PC limite le nombre de vidéos ouvertes par compte
    document.querySelectorAll("img[data-direct]").forEach((i) => { i.removeAttribute("src"); });
  }

  // ===============================================================================================================
  // Démarrage
  // ===============================================================================================================
  async function demarrer() {
    try {
      etat.info = await api("info", { sansJeton: true });
    } catch (e) {
      return afficherErreurDemarrage(e.message);
    }
    document.title = etat.info.nom ? `${etat.info.nom} — Flux` : "Flux";
    if (!etat.info.central) return afficherErreurDemarrage("Ce PC Flux n'est relié à aucun serveur Flux : vérifiez sa connexion à Internet.");
    if (!central.jeton) return ecranConnexion();
    try {
      await entrerSurCePc();
    } catch (e) {
      if (e.code === 401 && e.donnees?.code === "session") return ecranConnexion("Session expirée : reconnectez-vous.", "info");
      if (e.etape) return e.etape();
      ecranConnexion(e.message);
    }
  }

  function afficherErreurDemarrage(message) {
    monter(el("div", { class: "ecran-connexion" }, el("div", { class: "boite" }, marque("Flux", "Interface web"),
      el("div", { class: "msg erreur", texte: message }),
      el("button", { class: "btn principal large", texte: "Réessayer", onclick: () => location.reload() }))));
  }

  function monter(noeud) {
    arreterMinuteurs();
    $("#app").replaceChildren(noeud);
  }

  function marque(titre, sous) {
    return el("div", { class: "marque" }, el("img", { src: "icone.svg", alt: "" }),
      el("div", {}, el("h1", { texte: titre }), el("p", { texte: sous })));
  }

  // ===============================================================================================================
  // Compte Flux (serveur Flux Central) et clé de ce navigateur
  // ===============================================================================================================
  // Comme FluxLite : le compte est sur le serveur Flux ; ce PC n'accepte qu'un laissez-passer signé par le serveur,
  // lié à la clé de CE navigateur (créée ici, impossible à copier), plus une preuve signée avec elle.
  const CLE_CENTRAL = "flux.central.jeton";
  // « Se souvenir de moi » : jeton gardé dans le navigateur ; sinon, seulement pour cet onglet (et 12 h au plus)
  const central = {
    souvenir: true,
    get jeton() {
      try { return sessionStorage.getItem(CLE_CENTRAL) || stock.lire(CLE_CENTRAL, null); } catch { return stock.lire(CLE_CENTRAL, null); }
    },
    set jeton(v) {
      try { sessionStorage.removeItem(CLE_CENTRAL); localStorage.removeItem(CLE_CENTRAL); } catch { /* ignoré */ }
      if (!v) return;
      if (this.souvenir) stock.ecrire(CLE_CENTRAL, v);
      else { try { sessionStorage.setItem(CLE_CENTRAL, v); } catch { /* ignoré */ } }
    },
    compte: null,
    machine: null,
  };

  async function apiCentral(chemin, { methode = "GET", corps, jeton = true } = {}) {
    const h = { "X-Flux-Client": `web/${VERSION_WEB}` };
    if (corps !== undefined) h["Content-Type"] = "application/json";
    if (jeton && central.jeton) h.Authorization = `Bearer ${central.jeton}`;
    let r;
    try {
      r = await fetch(`${etat.info.central.replace(/\/+$/, "")}/api/app/${chemin}`, { method: methode, headers: h, cache: "no-store",
        credentials: "omit", body: corps !== undefined ? JSON.stringify(corps) : undefined });
    } catch {
      throw new ErreurApi("Le serveur Flux est injoignable : vérifiez la connexion à Internet.", 0);
    }
    let d = null;
    try { d = await r.json(); } catch { /* réponse vide */ }
    if (r.status === 401 && d?.code === "session") central.jeton = null;
    if (!r.ok) throw new ErreurApi(d?.erreur || `Erreur ${r.status}`, r.status, d);
    return d;
  }

  // Clé ECDSA P-256 de ce navigateur : non exportable, gardée dans IndexedDB (le navigateur seul peut s'en servir)
  const b64 = (octets) => btoa(String.fromCharCode(...new Uint8Array(octets)));
  function baseCles() {
    return new Promise((ok, ko) => {
      const r = indexedDB.open("flux-web", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("cles");
      r.onsuccess = () => ok(r.result);
      r.onerror = () => ko(r.error);
    });
  }
  async function cleNavigateur() {
    if (!crypto.subtle) throw new ErreurApi("Ce navigateur refuse la cryptographie sur cette page : ouvrez-la en https.", 0);
    let db = null;
    try { db = await baseCles(); } catch { /* navigation privée : clé pour cette visite seulement */ }
    const lire = () => new Promise((ok) => {
      if (!db) return ok(null);
      const r = db.transaction("cles").objectStore("cles").get("appareil");
      r.onsuccess = () => ok(r.result || null);
      r.onerror = () => ok(null);
    });
    let paire = await lire();
    if (!paire && cleNavigateur.memoire) paire = cleNavigateur.memoire;
    if (!paire) {
      paire = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, false, ["sign", "verify"]);
      cleNavigateur.memoire = paire;
      if (db) await new Promise((ok) => {
        const t = db.transaction("cles", "readwrite");
        t.objectStore("cles").put(paire, "appareil");
        t.oncomplete = ok; t.onerror = ok;
      });
    }
    return { paire, spki: b64(await crypto.subtle.exportKey("spki", paire.publicKey)) };
  }

  // Ouvre la session sur ce PC : laissez-passer du serveur + preuve signée par la clé du navigateur
  async function ouvrirSessionFlux() {
    const { paire, spki } = await cleNavigateur();
    const lp = await apiCentral(`machines/${central.machine.id}/laissez_passer`, { methode: "POST", corps: {} });
    const { defi } = await api("defi", { sansJeton: true });
    const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, paire.privateKey,
      new TextEncoder().encode(`fluxlite-acces:${defi}:${etat.info.cle}`));
    const d = await api("connexion", { methode: "POST", sansJeton: true, corps: {
      laissez_passer: lp.laissez_passer, cle_appareil: spki, defi, signature: b64(signature),
      appareil: appareil(), version_app: `web-${VERSION_WEB}` } });
    srvIci().jeton = d.jeton;
    return d.compte;
  }

  /** Après la connexion au compte : trouve ce PC dans les enregistreurs du compte, puis ouvre la session. */
  async function entrerSurCePc() {
    const moi = await apiCentral("moi");
    central.compte = moi.compte;
    central.machine = moi.machines.find((m) => m.cle === etat.info.cle) || null;
    if (!central.machine) {
      const invitation = moi.invitations.find((i) => i.machine_cle === etat.info.cle) || null;
      const erreur = new ErreurApi("", 403);
      erreur.etape = () => ecranSansAcces(invitation);
      throw erreur;
    }
    const profil = await ouvrirSessionFlux();
    etat.compte = { ...profil, prenom: moi.compte.prenom, nom: moi.compte.nom, mail: moi.compte.email,
      deux_facteurs: moi.compte.deux_facteurs };
    entrer();
  }

  // Session de ce PC expirée (ou droits changés) : un nouveau laissez-passer, sans redemander le mot de passe
  let renouvellement = null;
  function renouvelerSession() {
    if (!renouvellement) {
      renouvellement = ouvrirSessionFlux().then((profil) => {
        if (etat.compte) Object.assign(etat.compte, profil);
        return true;
      }, () => false).finally(() => { setTimeout(() => { renouvellement = null; }, 2000); });
    }
    return renouvellement;
  }

  // ===============================================================================================================
  // Connexion au compte Flux
  // ===============================================================================================================
  function ecranConnexion(message = "", genre = "erreur", mail = "") {
    etat.compte = null;
    const msg = el("div", { class: `msg ${genre}`, role: "alert", hidden: !message, texte: message });
    const champMail = el("input", { type: "email", id: "mail", autocomplete: "username", required: true, value: mail,
      inputmode: "email", autocapitalize: "none", spellcheck: false });
    const champMdp = el("input", { type: "password", id: "mdp", autocomplete: "current-password", required: true });
    const champCode = el("input", { id: "code", inputmode: "numeric", autocomplete: "one-time-code", maxlength: 12, spellcheck: false });
    const zoneCode = el("div", { class: "champ", hidden: true }, el("label", { for: "code", texte: "Code de double authentification" }),
      champCode, el("p", { class: "aide", texte: "Code à 6 chiffres de votre appli d'authentification, ou un code de secours." }));
    const caseSouvenir = el("input", { type: "checkbox", id: "souvenir", checked: true });
    const bouton = el("button", { class: "btn principal large", type: "submit", texte: "Se connecter" });
    const form = el("form", { class: "boite", onsubmit: async (e) => {
      e.preventDefault();
      msg.hidden = true;
      bouton.disabled = true;
      try {
        const { spki } = await cleNavigateur();
        central.souvenir = caseSouvenir.checked;
        const d = await apiCentral("connexion", { methode: "POST", jeton: false, corps: {
          email: champMail.value.trim(), mot_de_passe: champMdp.value, code: zoneCode.hidden ? undefined : champCode.value.trim(),
          appareil: appareil(), cle_appareil: spki, souvenir: caseSouvenir.checked } });
        if (d.etape === "deux_facteurs") {
          zoneCode.hidden = false; champCode.focus();
          return;
        }
        central.jeton = d.jeton;
        await entrerSurCePc();
      } catch (ex) {
        if (ex.etape) return ex.etape();
        msg.className = "msg erreur"; msg.textContent = ex.code === 403 && ex.donnees?.code === "a_verifier"
          ? `${ex.message} Confirmez-la dans l'appli FluxLite.` : ex.message;
        msg.hidden = false;
      } finally { bouton.disabled = false; }
    } },
    marque(etat.info.nom || "Flux", "Interface web · enregistreur Flux"),
    msg,
    el("div", { class: "champ" }, el("label", { for: "mail", texte: "Adresse e-mail du compte Flux" }), champMail),
    el("div", { class: "champ" }, el("label", { for: "mdp", texte: "Mot de passe" }), champMdp),
    zoneCode,
    el("label", { for: "souvenir", style: "display:flex;align-items:center;gap:8px;margin:4px 0 14px;cursor:pointer" }, caseSouvenir,
      el("span", { texte: "Se souvenir de moi" }),
      el("span", { class: "aide", style: "margin:0", texte: "(sinon : déconnexion à la fermeture de l'onglet)" })),
    bouton,
    el("p", { class: "aide", style: "margin-top:14px;text-align:center",
      texte: "Pas encore de compte ? Créez-le dans l'appli FluxLite. Mot de passe oublié : « Mot de passe oublié » dans FluxLite." }));
    monter(el("div", { class: "ecran-connexion" }, form));
    (mail ? champMdp : champMail).focus();
  }

  /** Compte connecté, mais pas membre de ce PC : réclamer le PC (code affiché sur son écran) ou accepter l'invitation. */
  function ecranSansAcces(invitation) {
    const libre = !etat.info.proprietaire;
    const msg = el("div", { class: "msg erreur", role: "alert", hidden: true });
    const champCode = el("input", { id: "prise", autocomplete: "off", autocapitalize: "characters", spellcheck: false,
      placeholder: "K7QH-M3PX-W9TD", maxlength: 20 });
    const reussir = () => entrerSurCePc().catch((ex) => { if (ex.etape) ex.etape(); else { msg.textContent = ex.message; msg.hidden = false; } });
    const blocInvitation = invitation ? el("div", { class: "carte", style: "margin:12px 0" },
      el("b", { texte: `Invitation de ${invitation.invite_par || "votre responsable"}` }),
      el("p", { class: "aide", texte: `Accès à « ${invitation.machine} » (${invitation.role === "admin" ? "administrateur" : "membre"}).` }),
      el("button", { class: "btn principal", type: "button", texte: "Accepter l'invitation", onclick: async () => {
        try { await apiCentral(`invitations/${invitation.id}/accepter`, { methode: "POST", corps: {} }); await reussir(); }
        catch (ex) { msg.textContent = ex.message; msg.hidden = false; }
      } })) : null;
    const form = el("form", { class: "boite", onsubmit: async (e) => {
      e.preventDefault();
      msg.hidden = true;
      try {
        await apiCentral("prise", { methode: "POST", corps: { cle: etat.info.cle, code: champCode.value } });
        await reussir();
      } catch (ex) {
        msg.textContent = ex.donnees?.code === "attente"
          ? "Cet enregistreur attend son activation par DMS Security (bêta fermée)." : ex.message;
        msg.hidden = false;
      }
    } },
    marque(etat.info.nom || "Flux", central.compte ? `${central.compte.prenom} ${central.compte.nom} · ${central.compte.email}` : ""),
    el("div", { class: "msg info", texte: "Votre compte n'a pas encore accès à cet enregistreur." }),
    msg, blocInvitation,
    libre ? [
      el("p", { class: "aide", texte: "Cet enregistreur n'a pas encore de propriétaire. C'est le vôtre ? Saisissez le code de prise de possession affiché sur l'écran du PC Flux (page FluxLite), ou scannez son QR code avec l'appli FluxLite." }),
      el("div", { class: "champ" }, el("label", { for: "prise", texte: "Code de prise de possession" }), champCode),
      el("button", { class: "btn principal large", type: "submit", texte: "Devenir propriétaire" }),
    ] : (invitation ? null : el("p", { class: "aide",
      texte: `Demandez au propriétaire de « ${etat.info.nom || "cet enregistreur"} » de vous inviter avec l'adresse ${central.compte?.email || "de votre compte"} (appli FluxLite › Compte › Gérer les accès), puis rechargez cette page.` })),
    el("div", { class: "lien-bas" }, el("button", { type: "button", texte: "Utiliser un autre compte", onclick: deconnecter })));
    monter(el("div", { class: "ecran-connexion" }, form));
  }

  async function deconnecter() {
    try { if (srvIci().jeton) await api("deconnexion", { methode: "POST" }); } catch { /* déjà déconnecté */ }
    try { if (central.jeton) await apiCentral("deconnexion", { methode: "POST", corps: {} }); } catch { /* idem */ }
    central.jeton = null;
    central.compte = null;
    central.machine = null;
    etat.ecoute++;
    etat.compte = null;
    srvIci().jeton = null;
    ecranConnexion("Vous êtes déconnecté.", "info");
  }

  function sessionPerdue(message) {
    if (!etat.compte) return;
    etat.ecoute++;
    etat.compte = null;
    srvIci().jeton = null;
    ecranConnexion(message || "Session expirée : reconnectez-vous.", "info");
  }

  function chargerServeurs() {
    const ici = srvIci();
    ici.nom = etat.compte.serveur || etat.info.nom || "Ce PC";
    ici.affiche = true;
    etat.serveurs = [ici];
  }
  function sauverServeurs() { /* un seul PC : celui qui sert cette page */ }

  // ===============================================================================================================
  // Application
  // ===============================================================================================================
  const VUES = {
    cameras: { titre: "Caméras", icone: "camera" },
    alertes: { titre: "Alertes", icone: "alerte" },
    pilotage: { titre: "Pilotage", icone: "pilotage" },
    compte: { titre: "Compte", icone: "compte" },
  };

  const droitPilotage = () => etat.serveurs.some((s) => (s.local ? etat.compte?.pilotage : s.compte?.pilotage) && (s.local || s.jeton));

  // Droits sur ce PC (donnés par le propriétaire, caméra par caméra)
  const droit = (nom) => !!etat.compte?.droits?.[nom];
  const voitAlertes = () => droit("journal") || droit("alertes");

  function entrer() {
    chargerServeurs();
    if (droit("alertes")) ecouterAlertes();
    if (!location.hash) history.replaceState(null, "", "#/cameras");
    router();
  }

  function router() {
    if (!etat.compte) return;
    const morceaux = location.hash.split("/");
    const vue = morceaux[1] || "cameras";
    if (vue === "camera" && morceaux[3]) return afficher("cameras", { srv: decodeURIComponent(morceaux[2]), id: decodeURIComponent(morceaux[3]) });
    afficher(VUES[vue] && (vue !== "pilotage" || droitPilotage()) && (vue !== "alertes" || voitAlertes()) ? vue : "cameras");
  }
  window.addEventListener("hashchange", router);

  function navigation() {
    const lien = (cle) => {
      const v = VUES[cle];
      const a = el("a", { href: `#/${cle}`, "aria-current": etat.vue === cle ? "page" : null }, ic(v.icone), el("span", { texte: v.titre }));
      if (cle === "alertes" && etat.nonLues) a.append(el("span", { class: "pastille", texte: etat.nonLues > 99 ? "99+" : String(etat.nonLues) }));
      return a;
    };
    const n = affiches().length;
    return el("nav", { class: "nav", "aria-label": "Navigation" },
      marque("Flux", n > 1 ? `${n} serveurs` : (etat.compte.serveur || etat.info.nom || "")),
      lien("cameras"), voitAlertes() ? lien("alertes") : null, droitPilotage() ? lien("pilotage") : null, lien("compte"),
      el("div", { class: "bas" },
        el("button", { class: "lien-nav", type: "button", onclick: feedback }, ic("message"), "Feedback"),
        el("div", { texte: `${etat.compte.prenom} ${etat.compte.nom}` })));
  }

  function majNavigation() {
    const nav = $(".nav");
    if (nav) nav.replaceWith(navigation());
  }

  function cadre(titre, sous, droite, contenu, retour = null) {
    return el("div", { class: "appli" }, navigation(),
      el("main", { class: "principal-zone" },
        el("header", { class: "entete" },
          retour ? el("a", { class: "btn-icone", href: retour, "aria-label": "Retour" }, ic("retour")) : null,
          el("div", { style: "min-width:0" }, el("h2", { texte: titre }),
            sous ? el("div", { class: "sous" }, sous) : null),
          el("div", { class: "droite" }, droite || [])),
        el("div", { class: "contenu" }, contenu)));
  }

  function afficher(vue, camera = null) {
    etat.vue = vue;
    etat.camera = camera;
    if (vue === "alertes") etat.nonLues = 0;
    if (vue === "cameras" && camera) return vueCamera(camera.srv, camera.id);
    ({ cameras: vueCameras, alertes: vueAlertes, pilotage: vuePilotage, compte: vueCompte })[vue]();
  }

  // Choix des serveurs affichés (tous, un ou plusieurs)
  function choixServeurs(surChange) {
    const connus = etat.serveurs.filter((s) => s.local || s.jeton);
    if (connus.length < 2) return null;
    const puce = (libelle, actif, onclick) => el("button", { class: `puce${actif ? " active" : ""}`, type: "button",
      "aria-pressed": String(actif), onclick }, libelle);
    const tous = connus.every((s) => s.affiche);
    return el("div", { class: "puces", role: "group", "aria-label": "Serveurs affichés" },
      puce("Tous les serveurs", tous, () => { connus.forEach((s) => { s.affiche = true; }); sauverServeurs(); surChange(); }),
      connus.map((s) => puce(s.nom, s.affiche && !tous, () => {
        if (tous) connus.forEach((x) => { x.affiche = x === s; });
        else { s.affiche = !s.affiche; if (!connus.some((x) => x.affiche)) s.affiche = true; }
        sauverServeurs(); surChange();
      })));
  }

  // --- caméras --------------------------------------------------------------------------------------------------------
  const ETATS = { direct: "En direct", alerte: "Alerte", chargement: "Démarrage…", arret: "Arrêtée" };

  function etiquetteEtat(cam) {
    const e = ETATS[cam.etat] ? cam.etat : "arret";
    return el("span", { class: `etiquette ${e}` }, el("span", { class: "point" }), ETATS[e]);
  }

  function rafraichirImage(img, srv, chemin) {
    // charge l'image suivante à côté, puis l'échange : pas de clignotement
    if (img.dataset.charge) return;
    img.dataset.charge = "1";
    const finir = (ok, url) => {
      delete img.dataset.charge;
      if (!ok) { img.hidden = true; img.nextSibling.hidden = false; return; }
      const ancienne = img.src;
      img.src = url; img.hidden = false; img.nextSibling.hidden = true;
      if (ancienne.startsWith("blob:")) URL.revokeObjectURL(ancienne);
    };
    urlImage(srv, `${chemin}&t=${Date.now()}`).then((u) => finir(true, u), () => finir(false));
  }

  async function chargerCameras(srv) {
    const d = await api("cameras", { srv });
    srv.cameras = d.cameras.map((c) => ({ ...c, srv: srv.id }));
    srv.detection = d.detection;
    srv.horsPlage = !!d.hors_plage;
    srv.entreprise = d.entreprise;
    srv.en_ligne = true;
    srv.erreur = "";
    if (srv.local && etat.compte.pilotage !== d.pilotage) { etat.compte.pilotage = d.pilotage; majNavigation(); }
    if (!srv.local && srv.compte) srv.compte.pilotage = d.pilotage;
    return d;
  }

  async function chargerToutes() {
    await Promise.all(affiches().map((s) => chargerCameras(s).catch((e) => {
      s.en_ligne = false; s.erreur = e.message; s.cameras = s.cameras || [];
    })));
    return affiches().flatMap((s) => (s.en_ligne ? s.cameras : []));
  }

  async function vueCameras() {
    const grille = el("div", { class: "grille" });
    const sous = el("span");
    const alertesSrv = el("div");
    const zone = el("div");
    monter(cadre("Caméras", sous, [], [zone, alertesSrv, grille]));
    const cartes = new Map();

    const filtre = choixServeurs(() => vueCameras());
    if (filtre) zone.append(filtre);

    function dessiner(cams) {
      const hs = affiches().filter((s) => !s.en_ligne);
      alertesSrv.replaceChildren(...hs.map((s) => el("div", { class: "msg erreur", texte: `${s.nom} : ${s.erreur || "injoignable"}` })));
      sous.textContent = cams.length ? `${cams.length} caméra(s)${plusieurs() ? ` · ${affiches().length} serveurs` : ""}` : "";
      if (!cams.length) {
        const ici = srvIci();
        grille.replaceChildren(el("div", { class: "vide", style: "grid-column:1/-1" }, ic("camera"), el("h3", { texte: "Aucune caméra" }),
          el("p", { texte: ici.entreprise === false && !plusieurs()
            ? "Votre compte n'est rattaché à aucune entreprise : demandez à votre responsable de vous en attribuer une."
            : "Aucune caméra n'est attribuée à votre entreprise pour l'instant." })));
        cartes.clear();
        return;
      }
      grille.querySelector(".vide")?.remove();
      const vus = new Set();
      for (const cam of cams) {
        const srv = srvPar(cam.srv);
        const cle = `${cam.srv}|${cam.id}`;
        vus.add(cle);
        let c = cartes.get(cle);
        if (!c) {
          const img = el("img", { alt: `Image de ${cam.nom}`, hidden: true, decoding: "async" });
          const rien = el("div", { class: "rien" }, ic("hors"), el("span", { texte: "Pas d'image" }));
          const etiq = el("span");
          const pers = el("span", { class: "etiquette droite" });
          const infos = el("span");
          const nomSrv = el("small", { class: "nom-serveur" });
          const carte = el("a", { class: "carte-cam", href: `#/camera/${encodeURIComponent(cam.srv)}/${encodeURIComponent(cam.id)}` },
            el("div", { class: "cadre-video" }, img, rien, etiq, pers),
            el("div", { class: "infos" }, el("div", { style: "min-width:0" }, el("strong", { texte: cam.nom }), nomSrv), infos));
          c = { carte, img, etiq, pers, infos, nomSrv };
          cartes.set(cle, c);
          grille.append(carte);
        }
        c.etiq.replaceWith(c.etiq = etiquetteEtat(cam));
        c.carte.classList.toggle("alerte", cam.etat === "alerte");
        c.pers.textContent = `${cam.personnes} pers.`;
        c.pers.hidden = cam.etat === "arret";
        c.nomSrv.textContent = plusieurs() ? srv.nom : "";
        c.infos.textContent = [cam.resolution, cam.fps ? `${cam.fps} i/s` : "", cam.detection ? (srv.horsPlage && srv.detection ? "hors plage horaire" : "") : "sans détection"].filter(Boolean).join(" · ");
        if (cam.etat !== "arret") rafraichirImage(c.img, srv, `cameras/${cam.id}/image?largeur=640`);
        else { c.img.hidden = true; c.img.nextSibling.hidden = false; }
      }
      for (const [cle, c] of cartes) if (!vus.has(cle)) { c.carte.remove(); cartes.delete(cle); }
    }

    try { dessiner(await chargerToutes()); } catch (e) { if (e.code !== 401) toast(e.message, "", "erreur"); }
    repeter(async () => { try { dessiner(await chargerToutes()); } catch { /* réessaie au tour suivant */ } }, 2500);
  }

  async function vueCamera(idSrv, id) {
    const srv = srvPar(idSrv);
    let cam = srv && (srv.cameras || []).find((c) => c.id === id);
    if (srv && !cam) {
      try { await chargerCameras(srv); } catch { /* traité plus bas */ }
      cam = (srv.cameras || []).find((c) => c.id === id);
    }
    if (!cam) {
      monter(cadre("Caméra", "", [], el("div", { class: "vide" }, ic("hors"), el("h3", { texte: "Caméra introuvable" }),
        el("p", { texte: "Elle a été retirée ou n'est plus attribuée à votre entreprise." })), "#/cameras"));
      return;
    }
    const pilote = () => (srv.local ? etat.compte.pilotage : srv.compte?.pilotage);
    const largeur = Math.min(1920, Math.max(640, Math.round(innerWidth * (devicePixelRatio || 1) / 160) * 160));
    const chemin = `cameras/${id}/flux?largeur=${largeur}`;
    const video = el("img", { alt: `Vidéo en direct de ${cam.nom}`, "data-direct": "1" });
    const rien = el("div", { class: "rien", hidden: true }, ic("hors"), el("span", { texte: "Caméra arrêtée" }));
    let etiq = el("span");
    const cadreVideo = el("div", { class: "cadre-video" }, video, rien, etiq);
    const infos = el("span", { class: "sous" });
    const panneau = el("div");
    let directOuvert = false, arreterDirect = null;

    const echecDirect = () => { directOuvert = false; video.hidden = true; rien.hidden = false; };
    function ouvrirDirect() {
      if (cam.etat === "arret") {
        if (arreterDirect) { arreterDirect(); arreterDirect = null; }
        video.removeAttribute("src"); video.hidden = true; rien.hidden = false; directOuvert = false; return;
      }
      if (!directOuvert) {
        arreterDirect = lireDirectDistant(srv, chemin, video, echecDirect);
        arrets.push(() => arreterDirect && arreterDirect());
        directOuvert = true;
      }
      video.hidden = false; rien.hidden = true;
    }

    const plein = el("button", { class: "btn petit fantome", type: "button", onclick: () => {
      if (document.fullscreenElement) document.exitFullscreen(); else cadreVideo.requestFullscreen?.();
    } }, ic("plein"), "Plein écran");

    const dernieresAlertes = el("div", { class: "liste-alertes" }, el("span", { class: "roue petite" }));
    async function chargerDernieres() {
      try {
        const d = await api(`journal?limite=5&camera=${encodeURIComponent(id)}`, { srv });
        dernieresAlertes.replaceChildren(...(d.journal.length ? d.journal.map((l) => ligneAlerte({ ...l, srv: srv.id }, true))
          : [el("span", { style: "color:var(--texte2);font-size:14px", texte: "Aucune alerte récente." })]));
      } catch { dernieresAlertes.replaceChildren(); }
    }

    function dessiner() {
      etiq.replaceWith(etiq = etiquetteEtat(cam));
      infos.textContent = [cam.personnes ? `${cam.personnes} personne(s)` : cam.etat === "arret" ? "" : "Personne",
        cam.resolution, cam.fps ? `${cam.fps} i/s` : ""].filter(Boolean).join(" · ");
      ouvrirDirect();
      const pc = srv.pilotage && srv.pilotage.cameras.find((c) => c.id === id);
      const blocs = [el("div", { class: "panneau" }, el("h3", { texte: "En ce moment" }),
        el("div", { class: "stats" },
          el("div", { class: "stat" }, el("b", { texte: String(cam.personnes || 0) }), el("span", { texte: "personne(s) à l'image" })),
          el("div", { class: "stat" }, el("b", { texte: cam.fps ? String(cam.fps) : "—" }), el("span", { texte: "images / seconde" }))))];
      if (pilote() && pc) {
        blocs.push(el("div", { class: "panneau" }, el("h3", { texte: "Commandes" }),
          ligneReglage("Caméra en marche", "Démarre ou arrête la lecture de cette caméra.",
            inter(pc.en_marche, (v) => piloter(srv, "camera.marche", v, id), { libelle: "Caméra en marche" })),
          ligneReglage("Détection", "Analyse des personnes et alertes de cette caméra.",
            inter(pc.detection, (v) => piloter(srv, "camera.detection", v, id), { libelle: "Détection" })),
          el("div", { class: "boutons", style: "margin-top:12px" },
            el("button", { class: "btn petit", type: "button", disabled: !pc.en_marche, onclick: async (e) => {
              const b = e.currentTarget;
              b.disabled = true;
              try { await piloter(srv, "camera.clip", true, id); toast("Vidéo enregistrée sur le PC Flux", "Les secondes précédentes sont comprises.", "ok"); }
              catch (err) { toast(err.message, "", "erreur"); }
              finally { b.disabled = false; }
            } }, ic("video"), "Enregistrer une vidéo"))));
      }
      blocs.push(el("div", { class: "panneau" }, el("h3", { texte: "Dernières alertes" }), dernieresAlertes));
      panneau.replaceChildren(...blocs);
    }

    monter(cadre(cam.nom, plusieurs() ? srv.nom : "", [], el("div", { class: "vue" },
      el("div", {}, cadreVideo, el("div", { class: "barre-video" }, plein, infos)), panneau), "#/cameras"));
    if (pilote()) { try { srv.pilotage = await api("pilotage", { srv }); } catch { srv.pilotage = null; } }
    dessiner();
    chargerDernieres();
    repeter(async () => {
      try {
        await chargerCameras(srv);
        const n = srv.cameras.find((c) => c.id === id);
        if (!n) { location.hash = "#/cameras"; return; }
        cam = n;
        if (pilote()) srv.pilotage = await api("pilotage", { srv });
        dessiner();
      } catch { /* réessaie */ }
    }, 3000);
    repeter(chargerDernieres, 15000);
  }

  // vidéo en pause quand l'onglet est caché (le PC n'encode pas pour rien), reprise au retour
  document.addEventListener("visibilitychange", () => {
    document.querySelectorAll("img[data-direct]").forEach((i) => {
      if (i.src.startsWith("blob:")) return;  // vidéo d'un autre PC : la connexion reste ouverte
      if (document.hidden) { i.dataset.reprendre = i.getAttribute("src") || ""; i.removeAttribute("src"); }
      else if (i.dataset.reprendre) { i.src = i.dataset.reprendre.replace(/&t=\d+/, `&t=${Date.now()}`); delete i.dataset.reprendre; }
    });
  });

  // --- alertes -------------------------------------------------------------------------------------------------------
  function imagePhoto(l, attrs = {}) {
    const srv = srvPar(l.srv) || srvIci();
    const img = el("img", { alt: "", ...attrs });
    urlImage(srv, `journal/${l.id}/photo`).then((u) => { img.src = u; }, () => { img.alt = "Photo indisponible"; });
    return img;
  }

  function voirPhoto(l) {
    const fermer = fenetre(el("figure", { style: "margin:0;text-align:center", onclick: () => fermer() },
      imagePhoto(l, { alt: `Photo de l'alerte : ${l.texte}` }),
      el("figcaption", { style: "color:#E7EEF8;margin-top:10px", texte: `${l.camera} · ${date(l.heure)}` })));
  }

  function ligneAlerte(l, compacte = false) {
    const srv = srvPar(l.srv);
    const vignette = el("button", { class: "vignette", type: "button", disabled: !l.photo, "aria-label": l.photo ? "Agrandir la photo" : null,
      onclick: () => voirPhoto(l) },
      l.photo ? imagePhoto(l, { loading: "lazy" }) : ic(l.niveau === "video" ? "video" : "image"));
    if (compacte) vignette.style.width = "84px";
    return el("div", { class: `alerte-ligne${l.prioritaire ? " prioritaire" : ""}` }, vignette,
      el("div", { class: "txt" }, el("b", { texte: l.texte }),
        el("div", { class: "meta" },
          el("span", { class: `niv ${l.niveau}`, texte: NOMS_NIVEAUX[l.niveau] || l.niveau }),
          compacte ? null : el("span", { texte: l.camera }),
          !compacte && plusieurs() && srv ? el("span", { class: "nom-serveur", texte: srv.nom }) : null,
          el("time", { datetime: new Date(l.heure * 1000).toISOString(), title: date(l.heure), texte: quand(l.heure) }))));
  }

  async function vueAlertes() {
    const liste = el("div", { class: "liste-alertes" });
    const plus = el("div", { class: "plus" });
    const choix = el("select", { "aria-label": "Caméra", onchange: () => { etat.filtreCamera = choix.value; recharger(); } },
      el("option", { value: "", texte: "Toutes les caméras" }));
    const notif = ("Notification" in window && Notification.permission === "default")
      ? el("button", { class: "btn petit fantome", type: "button", onclick: async (e) => {
        const b = e.currentTarget;
        const r = await Notification.requestPermission();
        b.remove();
        toast(r === "granted" ? "Notifications activées" : "Notifications refusées",
          r === "granted" ? "Vous serez prévenu même si cet onglet est en arrière-plan." : "", r === "granted" ? "ok" : "");
      } }, ic("cloche"), "Prévenir sur cet appareil") : null;
    const zone = el("div", { class: "filtres" }, choix);
    monter(cadre("Alertes", "", [notif], [choixServeurs(() => vueAlertes()), zone, liste, plus]));

    try { await chargerToutes(); } catch { /* la liste reste vide */ }
    for (const s of affiches()) for (const c of s.cameras || []) {
      choix.append(el("option", { value: `${s.id}|${c.id}`, texte: plusieurs() ? `${c.nom} · ${s.nom}` : c.nom }));
    }
    choix.value = [...choix.options].some((o) => o.value === etat.filtreCamera) ? etat.filtreCamera : "";
    const fins = new Map();  // serveur -> plus ancien identifiant chargé (pagination par serveur)

    async function charger(suite = false) {
      const [srvCam, idCam] = choix.value ? choix.value.split("|") : [null, null];
      const cibles = affiches().filter((s) => !srvCam || s.id === srvCam).filter((s) => !suite || fins.get(s.id) !== 0);
      const morceaux = await Promise.all(cibles.map(async (s) => {
        const p = new URLSearchParams({ limite: "30" });
        if (idCam) p.set("camera", idCam);
        if (suite && fins.get(s.id)) p.set("avant", fins.get(s.id));
        try {
          const d = await api(`journal?${p}`, { srv: s });
          fins.set(s.id, d.journal.length < 30 ? 0 : d.journal[d.journal.length - 1].id);
          return d.journal.map((l) => ({ ...l, srv: s.id }));
        } catch { fins.set(s.id, 0); return []; }
      }));
      return morceaux.flat().sort((a, b) => b.heure - a.heure);
    }
    function dessinerPlus() {
      const reste = [...fins.values()].some((v) => v);
      plus.replaceChildren(!reste || !etat.journal.length ? [] :
        el("button", { class: "btn", type: "button", texte: "Afficher plus", onclick: async (e) => {
          e.target.disabled = true;
          try {
            const suite = await charger(true);
            etat.journal.push(...suite);
            liste.append(...suite.map((l) => ligneAlerte(l)));
          } catch (err) { toast(err.message, "", "erreur"); }
          dessinerPlus();
        } }));
    }
    async function recharger() {
      liste.replaceChildren(el("div", { class: "vide" }, el("span", { class: "roue" })));
      fins.clear();
      try {
        etat.journal = await charger();
        liste.replaceChildren(...(etat.journal.length ? etat.journal.map((l) => ligneAlerte(l))
          : [el("div", { class: "vide" }, ic("alerte"), el("h3", { texte: "Aucune alerte" }),
            el("p", { texte: `Les alertes des ${etat.info.conservation_journal || 7} derniers jours apparaissent ici, en direct.` }))]));
      } catch (e) { liste.replaceChildren(el("div", { class: "msg erreur", texte: e.message })); }
      dessinerPlus();
    }
    await recharger();
    // les heures « il y a 3 min » restent justes
    repeter(() => liste.querySelectorAll("time").forEach((t) => { t.textContent = quand(Date.parse(t.dateTime) / 1000); }), 30000);
  }

  // écoute des nouvelles alertes de chaque serveur (attente longue, comme le service de notifications du téléphone)
  function ecouterAlertes() {
    const tour = ++etat.ecoute;
    for (const s of etat.serveurs) ecouterServeur(s, tour);
  }

  async function ecouterServeur(srv, tour) {
    let depuis = null;
    while (tour === etat.ecoute && etat.compte && (srv.local || srv.jeton) && etat.serveurs.includes(srv)) {
      try {
        const d = await api(depuis === null ? "alertes/attente" : `alertes/attente?depuis=${depuis}&delai=40`, { srv });
        if (tour !== etat.ecoute) return;
        if (depuis !== null && d.evenements.length) nouvellesAlertes(d.evenements.map((l) => ({ ...l, srv: srv.id })));
        depuis = d.dernier || 0;
      } catch (e) {
        if (e.code === 401) return;
        await new Promise((r) => setTimeout(r, 5000));
      }
    }
  }

  function nouvellesAlertes(evenements) {
    const surAlertes = etat.vue === "alertes" && !document.hidden;
    const srv = srvPar(evenements[0].srv);
    if (srv && !srv.affiche) return;
    if (etat.vue === "alertes") {
      const liste = $(".contenu .liste-alertes");
      const filtre = etat.filtreCamera;
      const visibles = evenements.filter((l) => !filtre || `${l.srv}|${l.camera_id}` === filtre);
      if (liste && visibles.length) {
        if (!etat.journal.length) liste.replaceChildren();
        for (const l of visibles) {
          etat.journal.unshift(l);
          const n = ligneAlerte(l);
          n.classList.add("nouvelle");
          liste.prepend(n);
        }
      }
    }
    if (!surAlertes) {
      etat.nonLues += evenements.length;
      majNavigation();
    }
    for (const l of evenements.slice(-3)) {
      if (l.niveau !== "alerte" && !surAlertes) continue;
      const titre = plusieurs() && srv ? `${l.camera} · ${srv.nom}` : l.camera;
      if (!surAlertes) toast(titre, l.texte, "alerte", () => { location.hash = "#/alertes"; });
      if (document.hidden && "Notification" in window && Notification.permission === "granted") {
        try {
          const n = new Notification(`${l.prioritaire ? "⚠ " : ""}${titre}`, { body: l.texte, tag: `flux-${l.srv}-${l.id}`, icon: "icone.svg" });
          n.onclick = () => { window.focus(); location.hash = "#/alertes"; n.close(); };
        } catch { /* non disponible sur ce navigateur */ }
      }
    }
  }

  // --- pilotage --------------------------------------------------------------------------------------------------------
  async function piloter(srv, cle, valeur, camera = null) {
    const corps = { cle, valeur };
    if (camera) corps.camera = camera;
    srv.pilotage = await api("pilotage", { methode: "POST", corps, srv });
    return srv.pilotage;
  }

  function ligneReglage(titre, texte, controle, pile = false) {
    return el("div", { class: pile ? "reglage pile" : "reglage" }, el("div", { class: "txt" }, el("b", { texte: titre }), texte ? el("span", { texte }) : null), controle);
  }

  async function vuePilotage() {
    const pilotables = etat.serveurs.filter((s) => (s.local ? etat.compte.pilotage : s.compte?.pilotage) && (s.local || s.jeton));
    if (!pilotables.length) { location.hash = "#/cameras"; return; }
    let srv = pilotables.find((s) => s.id === etat.pilotageSrv) || pilotables[0];
    etat.pilotageSrv = srv.id;
    const zone = el("div", { class: "colonnes" }, el("div", { class: "vide" }, el("span", { class: "roue" })));
    const tous = el("input", { type: "checkbox", id: "p_tous" });
    const choix = pilotables.length > 1 ? el("div", { class: "filtres" },
      el("select", { "aria-label": "Serveur piloté", onchange: (e) => { etat.pilotageSrv = e.target.value; vuePilotage(); } },
        pilotables.map((s) => el("option", { value: s.id, texte: s.nom, selected: s === srv }))),
      el("label", { class: "case", style: "margin:0" }, tous, pilotables.length > 2 ? `Appliquer aussi aux ${pilotables.length - 1} autres serveurs` : "Appliquer aussi à l'autre serveur")) : null;
    monter(cadre("Pilotage", "Les changements s'appliquent tout de suite sur le PC Flux", [], [choix, zone]));

    // réglages généraux : sur ce serveur, et sur tous les serveurs pilotables si la case est cochée
    async function regler(cle, valeur) {
      await piloter(srv, cle, valeur);
      if (tous.checked) {
        const autres = pilotables.filter((s) => s !== srv);
        const res = await Promise.allSettled(autres.map((s) => piloter(s, cle, valeur)));
        const echecs = res.filter((r) => r.status === "rejected").length;
        if (echecs) toast(`${echecs} serveur(s) n'ont pas pu être modifiés`, "", "erreur");
      }
    }

    function dessiner() {
      const p = srv.pilotage;
      const niveau = el("select", { "aria-label": "Niveau de scan", onchange: async () => {
        niveau.disabled = true;
        try { await regler("detection.niveau", niveau.value); toast("Niveau de scan changé", "", "ok"); }
        catch (e) { toast(e.message, "", "erreur"); }
        dessiner();
      } }, p.niveaux.map((n) => el("option", { value: n.cle, texte: n.nom, selected: n.cle === p.niveau })));
      const texteNiveau = (p.niveaux.find((n) => n.cle === p.niveau) || {}).texte || "";

      const delai = (cle, titre, texte) => {
        const champ = el("input", { type: "number", min: 0, max: 1440, step: 1, value: Math.round(p.delais[cle] ?? 0),
          style: "width:96px;min-height:38px", "aria-label": titre });
        champ.addEventListener("change", async () => {
          const v = Number(champ.value);
          if (!(v >= 0 && v <= 1440)) { toast("Délai invalide", "Entre 0 et 1440 minutes.", "erreur"); return; }
          try { await regler(cle, v); toast(`${titre} : ${v} min`, "", "ok"); } catch (e) { toast(e.message, "", "erreur"); }
        });
        return ligneReglage(titre, texte, el("div", { class: "champ", style: "margin:0;display:flex;align-items:center;gap:6px" }, champ, "min"));
      };

      // Plage horaire (Flux 0.10.1) : la détection ne tourne qu'entre deux heures, certains jours
      function blocHoraire(p) {
        const h = { ...p.horaire, jours: [...p.horaire.jours] };
        const JOURS = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"];
        const debut = el("input", { type: "time", value: h.debut, "aria-label": "Début", style: "min-height:38px" });
        const fin = el("input", { type: "time", value: h.fin, "aria-label": "Fin", style: "min-height:38px" });
        const jours = el("div", { class: "filtres", style: "margin:8px 0 0;gap:6px" }, JOURS.map((j, i) => {
          const b = el("button", { type: "button", class: "puce" + (h.jours.includes(i) ? " active" : ""), texte: j, "aria-pressed": String(h.jours.includes(i)),
            onclick: () => {
              h.jours = h.jours.includes(i) ? h.jours.filter((x) => x !== i) : [...h.jours, i].sort();
              b.classList.toggle("active", h.jours.includes(i)); b.setAttribute("aria-pressed", String(h.jours.includes(i)));
            } });
          return b;
        }));
        const enregistrer = async (actif) => {
          if (!h.jours.length) { toast("Choisissez au moins un jour", "", "erreur"); return; }
          try {
            await regler("horaire", { actif, debut: debut.value || "06:00", fin: fin.value || "22:00", jours: h.jours });
            toast(actif ? "Plage horaire enregistrée" : "Plage horaire désactivée", "", "ok");
          } catch (e) { toast(e.message, "", "erreur"); }
          try { srv.pilotage = await api("pilotage", { srv }); } catch { /* garder l'affichage */ }
          dessiner();
        };
        const etatTexte = p.horaire.actif ? `${p.horaire_texte || ""}${p.hors_plage ? " — en ce moment : hors plage (détection en pause)." : " — en ce moment : détection active."}`
          : "Désactivée : la détection tourne à toute heure.";
        return el("div", { class: "reglage pile" },
          el("div", { class: "txt" }, el("b", { texte: "Plage horaire" }), el("span", { texte: etatTexte })),
          el("div", { style: "display:flex;flex-wrap:wrap;align-items:center;gap:8px" },
            inter(p.horaire.actif, (v) => enregistrer(v), { libelle: "Plage horaire" }),
            el("span", { texte: "de", style: "color:var(--texte2)" }), debut, el("span", { texte: "à", style: "color:var(--texte2)" }), fin),
          jours,
          el("div", { class: "boutons", style: "margin-top:10px" },
            el("button", { class: "btn petit principal", type: "button", onclick: () => enregistrer(true) }, "Enregistrer la plage"),
            el("span", { style: "font-size:12.5px;color:var(--texte3)", texte: "Fin plus tôt que le début = la nuit (22:00 → 06:00)." })));
      }

      zone.replaceChildren(
        el("div", {},
          el("div", { class: "panneau" }, el("h3", { texte: "Aujourd'hui" }),
            el("div", { class: "stats" },
              el("div", { class: "stat" }, el("b", { texte: String(p.statistiques?.personnes ?? 0) }), el("span", { texte: "personnes" })),
              el("div", { class: "stat" }, el("b", { texte: String(p.statistiques?.actions_aujourdhui ?? 0) }), el("span", { texte: "actions" }))),
            p.calcul ? el("p", { style: "margin:12px 0 0;font-size:13px;color:var(--texte2)",
              texte: `Calcul : ${p.calcul}${p.carte_nvidia ? " (carte NVIDIA)" : ""}` }) : null),
          el("div", { class: "panneau" }, el("h3", { texte: "Détection" }),
            ligneReglage("Détection", "Toutes les caméras : analyse et alertes.",
              inter(p.detection, async (v) => { await regler("detection.actif", v); dessiner(); }, { libelle: "Détection" })),
            ligneReglage("Niveau de scan", texteNiveau, niveau, true),
            p.horaire ? blocHoraire(p) : null)),
        el("div", {},
          el("div", { class: "panneau" }, el("h3", { texte: "Caméras" }),
            p.cameras.length ? p.cameras.map((c) => el("div", { class: "reglage" },
              el("div", { class: "txt" }, el("b", { texte: c.nom }), el("span", { texte: c.en_marche ? "En marche" : "Arrêtée" })),
              el("label", { style: "display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--texte2)" }, "Marche",
                inter(c.en_marche, async (v) => { await piloter(srv, "camera.marche", v, c.id); dessiner(); }, { libelle: `${c.nom} en marche` })),
              el("label", { style: "display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--texte2)" }, "Détection",
                inter(c.detection, async (v) => { await piloter(srv, "camera.detection", v, c.id); }, { libelle: `Détection de ${c.nom}` }))))
              : el("p", { style: "color:var(--texte2);margin:0", texte: "Aucune caméra attribuée." }))),
        el("div", {},
          el("div", { class: "panneau" }, el("h3", { texte: "Notifications" }),
            p.canaux.map((c) => ligneReglage(c.nom, c.configure ? "" : "À configurer d'abord dans Flux (Réglages › Notifications).",
              inter(c.actif, async (v) => { await regler(c.cle, v); }, { desactive: !c.configure && !c.actif, libelle: c.nom })))),
          el("div", { class: "panneau" }, el("h3", { texte: "Délais" }),
            delai("notif.delai", "Entre deux notifications", "Pour une même caméra."),
            delai("mail.delai", "Entre deux mails", ""))));
    }

    try {
      srv.pilotage = await api("pilotage", { srv });
      dessiner();
    } catch (e) {
      zone.replaceChildren(el("div", { class: "msg erreur", texte: e.message }));
      return;
    }
    repeter(async () => {
      if (document.activeElement && ["INPUT", "SELECT"].includes(document.activeElement.tagName)) return;
      try { srv.pilotage = await api("pilotage", { srv }); dessiner(); } catch { /* réessaie */ }
    }, 8000);
  }

  // --- compte ----------------------------------------------------------------------------------------------------------
  const LIBELLES_DROITS = { direct: "Vidéo en direct", journal: "Journal et photos", alertes: "Alertes", pilotage: "Pilotage",
    commandes: "Marche / arrêt des caméras", armement: "Alarme", reglages: "Réglages de la détection" };
  const LIBELLES_ROLES = { detenteur: "Propriétaire", admin: "Administrateur", membre: "Membre" };

  async function vueCompte() {
    const c = etat.compte, i = etat.info;
    const droits = c.droits || {};
    const liste = Object.keys(LIBELLES_DROITS).filter((k) => droits[k]).map((k) => LIBELLES_DROITS[k]);
    const cams = droits.cameras === "*" || droits.cameras == null ? "toutes les caméras"
      : `${droits.cameras.length} caméra(s) : ${droits.cameras.join(", ")}`;
    monter(cadre("Compte", `${c.prenom} ${c.nom}`, null, el("div", { class: "grille-compte" },
      el("div", { class: "panneau" }, el("h3", { texte: "Votre compte Flux" }),
        el("dl", { class: "def" },
          el("dt", { texte: "Nom" }), el("dd", { texte: `${c.prenom} ${c.nom}` }),
          el("dt", { texte: "Adresse" }), el("dd", { texte: c.mail || "—" }),
          el("dt", { texte: "Double authentification" }), el("dd", { texte: c.deux_facteurs ? "Activée" : "Non activée" })),
        el("p", { class: "aide", style: "margin:12px 0 0",
          texte: "Mot de passe, double authentification et invitations se gèrent dans l'appli FluxLite (onglet Compte)." }),
        el("div", { class: "boutons", style: "margin-top:12px" },
          el("button", { class: "btn petit", type: "button", onclick: deconnecter }, ic("sortie"), "Se déconnecter"))),
      el("div", { class: "panneau" }, el("h3", { texte: `Sur ${c.serveur || i.nom || "ce PC"}` }),
        el("dl", { class: "def" },
          el("dt", { texte: "Rôle" }), el("dd", { texte: LIBELLES_ROLES[c.role] || c.role_libelle || c.role }),
          el("dt", { texte: "Droits" }), el("dd", { texte: liste.length ? liste.join(", ") : "aucun" }),
          el("dt", { texte: "Caméras" }), el("dd", { texte: cams })),
        el("p", { class: "aide", style: "margin:12px 0 0",
          texte: "Chaque accès (vidéo, journal, réglage) est noté dans le journal des accès de ce PC. Les droits sont donnés par le propriétaire." })),
      el("div", { class: "panneau" }, el("h3", { texte: "À propos" }),
        el("dl", { class: "def" },
          el("dt", { texte: "Flux" }), el("dd", { texte: i.version_flux || "—" }),
          el("dt", { texte: "Interface web" }), el("dd", { texte: VERSION_WEB })),
        el("p", { style: "margin:12px 0 0;color:var(--texte2);font-size:13px",
          texte: "Flux a été conçu et développé avec l'aide d'outils d'intelligence artificielle (assistant de programmation), sous la direction et la vérification de son auteur. Aucune donnée de ce PC n'est envoyée à un service d'IA." }),
        el("p", { style: "margin:8px 0 0;color:var(--texte3);font-size:12px", texte: "Crédits : conception, choix des fonctions, tests et validation par DMS Security. Code et textes écrits en partie avec l'assistant d'IA Claude (Anthropic), qui cède à l'utilisateur ses droits éventuels sur ce qu'il produit. La licence AGPL-3.0 couvre l'apport humain ; les parties produites uniquement par l'IA peuvent ne pas être protégées par le droit d'auteur." }),
        el("div", { class: "boutons", style: "margin-top:12px" },
          el("button", { class: "btn petit", type: "button", onclick: feedback }, ic("message"), "Feedback"))))));
  }

  demarrer();
})();
