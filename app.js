const API_BASE = "https://pairwise-api-ndyj.onrender.com";
const TOKEN_KEY = "pairwise_access_token";

let accessToken = localStorage.getItem(TOKEN_KEY) || "";
let currentUser = null;
let currentPlan = { max_photos: 3, daily_likes_limit: 10, video_calls_allowed: false };
let rankedCandidates = [];
let matches = [];
let activeMatchId = null;
let localStream = null;
let ws = null;

function setStatus(msg) {
  const el = document.getElementById("global-status");
  if (el) el.textContent = msg;
}

function switchView(id) {
  document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.remove("active"));
  const targetEl = document.getElementById(id);
  if (targetEl) targetEl.classList.add("active");
  const btn = document.querySelector(`.nav-btn[data-target="${id}"]`);
  if (btn) btn.classList.add("active");
}

function switchTab(tabName) {
  const map = {
    discover: "match-view",
    match: "match-view",
    matches: "chat-view",
    chat: "chat-view",
    profile: "profile-view",
    plans: "premium-view",
    premium: "premium-view",
  };
  const key = String(tabName || "").toLowerCase();
  const targetId = map[key] || tabName;
  switchView(targetId);

  if (targetId === "match-view") rankCandidates();
  if (targetId === "chat-view") loadMatches();
  if (targetId === "profile-view") loadMyProfile();
  if (targetId === "premium-view") loadReceipts();
}

window.switchView = switchView;
window.switchTab = switchTab;

function authHeaders(isJson = true) {
  const h = {};
  if (isJson) h["Content-Type"] = "application/json";
  if (accessToken) h["Authorization"] = `Bearer ${accessToken}`;
  return h;
}

function toggleApiMode() {
  setStatus(`Connected to ${API_BASE}`);
}

function openAuthModal(mode = "login") {
  const modal = document.getElementById("auth-modal");
  if (modal) {
    modal.classList.remove("hidden");
    modal.style.display = "block";
  }
  const loginForm = document.getElementById("login-form");
  const registerForm = document.getElementById("register-form");
  if (mode === "register" && registerForm && loginForm) {
    registerForm.style.display = "block";
    loginForm.style.display = "none";
  } else if (loginForm && registerForm) {
    loginForm.style.display = "block";
    registerForm.style.display = "none";
  }
  const focusInput =
    mode === "register"
      ? document.getElementById("reg-name") || document.getElementById("reg-email")
      : document.getElementById("login-email");
  if (focusInput) focusInput.focus();
}

window.toggleApiMode = toggleApiMode;
window.openAuthModal = openAuthModal;

async function apiFetch(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail =
      typeof data.detail === "string"
        ? data.detail
        : JSON.stringify(data.detail || `HTTP ${res.status}`);
    throw new Error(detail);
  }
  return data;
}

function formatReceiptAmount(amount, currency) {
  const num = Number(amount || 0);
  if (currency === "NGN") {
    return `₦${num.toLocaleString()} NGN`;
  }
  return `$${num.toFixed(2)} ${currency || "USD"}`;
}

function updateUserUI() {
  if (!currentUser) return;
  const tier = (currentUser.plan_tier || "free").toUpperCase();
  const limit = currentPlan.daily_likes_limit;
  const limitText =
    limit === null || limit === undefined
      ? `${currentUser.daily_likes_used}/∞`
      : `${currentUser.daily_likes_used}/${limit}`;

  const badgeEl = document.getElementById("user-badge");
  if (badgeEl) {
    badgeEl.textContent = `${currentUser.full_name} • ${tier} • Likes: ${limitText}`;
  }

  const photoLimitEl = document.getElementById("photo-limit-label");
  if (photoLimitEl) {
    photoLimitEl.textContent = `${(currentUser.photos || []).length} / ${currentPlan.max_photos || 3}`;
  }

  const fieldMap = [
    ["prof-name", currentUser.full_name || ""],
    ["prof-role", currentUser.role_title || ""],
    ["prof-city", currentUser.city || ""],
    ["prof-intent", currentUser.relationship_intent || ""],
    ["prof-bio", currentUser.bio || ""],
    ["prof-interests", (currentUser.interests || []).join(", ")],
  ];
  for (const [id, val] of fieldMap) {
    const el = document.getElementById(id);
    if (el) el.value = val;
  }

  renderPhotoGallery(currentUser.photos || []);
}

async function loadMyProfile() {
  try {
    const data = await apiFetch("/api/profile/me", { headers: authHeaders(true) });
    currentUser = data.user;
    currentPlan = data.plan || currentPlan;
    updateUserUI();
  } catch (err) {
    if (accessToken) {
      accessToken = "";
      localStorage.removeItem(TOKEN_KEY);
      return loadMyProfile();
    }
    setStatus(`API notice: ${err.message}`);
  }
}

async function handleLogin(e) {
  e.preventDefault();
  setStatus("Logging in...");
  try {
    const data = await apiFetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: document.getElementById("login-email").value,
        password: document.getElementById("login-password").value,
      }),
    });
    accessToken = data.access_token;
    localStorage.setItem(TOKEN_KEY, accessToken);
    await loadMyProfile();
    await rankCandidates();
    await loadMatches();
    switchView("match-view");
    setStatus(`Logged in as ${currentUser.full_name}`);
  } catch (err) {
    setStatus(`Login error: ${err.message}`);
  }
}

async function handleRegister(e) {
  e.preventDefault();
  setStatus("Creating account...");
  try {
    const data = await apiFetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        full_name: document.getElementById("reg-name").value,
        age: parseInt(document.getElementById("reg-age").value, 10),
        gender: document.getElementById("reg-gender").value,
        city: document.getElementById("reg-city").value,
        email: document.getElementById("reg-email").value,
        password: document.getElementById("reg-password").value,
      }),
    });
    accessToken = data.access_token;
    localStorage.setItem(TOKEN_KEY, accessToken);
    await loadMyProfile();
    await rankCandidates();
    await loadMatches();
    switchView("match-view");
    setStatus(`Account created for ${currentUser.full_name}`);
  } catch (err) {
    setStatus(`Registration error: ${err.message}`);
  }
}

async function rankCandidates() {
  setStatus("Ranking candidates with AI...");
  try {
    const data = await apiFetch("/api/recommendations/rank", {
      method: "POST",
      headers: authHeaders(true),
      body: JSON.stringify({
        min_age: 18,
        max_age: 65,
        max_distance_km: parseFloat(document.getElementById("pref-distance")?.value) || 25.0,
        intent: document.getElementById("pref-intent")?.value || "any",
        interested_in: document.getElementById("pref-interested-in")?.value || "Everyone",
        ai_lifestyle_weight: parseFloat(document.getElementById("pref-ai-weight")?.value) || 0.7,
        dealbreaker_tag: document.getElementById("pref-dealbreaker")?.value || "",
        sort_by: document.getElementById("pref-sort")?.value || "ai_desc",
      }),
    });
    rankedCandidates = data.candidates || [];
    renderPair();
    setStatus(`AI ranked ${data.count} compatible profiles`);
  } catch (err) {
    setStatus(`Ranking error: ${err.message}`);
  }
}

function renderPair() {
  const container = document.getElementById("pair-container");
  if (!container) return;
  container.innerHTML = "";
  if (rankedCandidates.length === 0) {
    container.innerHTML = `<div class="card"><p>No remaining candidates match your filters—or you've reviewed everyone!</p></div>`;
    return;
  }

  rankedCandidates.slice(0, 2).forEach(item => {
    const p = item.profile;
    const shared = new Set((item.shared_interests || []).map(s => s.toLowerCase()));
    const primaryPhoto = (p.photos || []).find(ph => ph.is_primary) || (p.photos || [])[0];
    const avatarHtml = primaryPhoto
      ? `<img src="${API_BASE}${primaryPhoto.url}" alt="${p.full_name}" />`
      : p.full_name.slice(0, 2).toUpperCase();
    const tagsHtml = (p.interests || [])
      .map(tag => `<span class="tag ${shared.has(tag.toLowerCase()) ? "shared" : ""}">${tag}</span>`)
      .join("");
    const traits = p.traits || { warmth: 0.85, curiosity: 0.85 };

    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <span class="ai-badge">✨ ${item.ai_score}% AI Match (${item.cosine_pct}% Trait Cosine)</span>
      <div class="avatar-lg">${avatarHtml}</div>
      <h3>${p.full_name}, ${p.age}</h3>
      <p style="font-size:.82rem; color:var(--muted); margin-bottom:.5rem;">${p.role_title} • ${p.city} (${p.distance_km} km) • ${p.relationship_intent}</p>
      <div>${tagsHtml}</div>
      <p style="font-size:.92rem; margin:.6rem 0;">"${p.bio}"</p>
      <div class="trait-row"><span>Warmth: ${Math.round((traits.warmth || 0.8) * 100)}%</span><span>Curiosity: ${Math.round((traits.curiosity || 0.8) * 100)}%</span></div>
      <div class="icebreaker-box"><strong>AI Icebreaker:</strong> ${item.icebreaker}</div>
      <div class="form-group" style="margin-top:.6rem;"><input type="text" id="note-${p.id}" placeholder="Optional opening note..." /></div>
      <div style="display:flex; gap:.5rem;">
        <button class="btn-outline" onclick="submitSwipe('${p.id}', 'pass')">Pass</button>
        <button class="btn" style="flex:1;" onclick="submitSwipe('${p.id}', 'like')">Like</button>
        <button class="btn btn-spark" onclick="submitSwipe('${p.id}', 'spark')">⚡ Spark</button>
      </div>
    `;
    container.appendChild(card);
  });
}

async function submitSwipe(targetId, direction) {
  const noteEl = document.getElementById(`note-${targetId}`);
  const opening_note = noteEl ? noteEl.value.trim() || null : null;
  try {
    const data = await apiFetch("/api/swipes", {
      method: "POST",
      headers: authHeaders(true),
      body: JSON.stringify({ target_id: targetId, direction, opening_note }),
    });
    if (currentUser) {
      currentUser.daily_likes_used = data.daily_likes_used;
      updateUserUI();
    }
    rankedCandidates = rankedCandidates.filter(c => c.profile.id !== targetId);
    renderPair();
    if (data.matched && data.match) {
      setStatus(`🎉 It's a Match with ${data.match.partner.full_name}!`);
      await loadMatches();
    } else {
      setStatus(`Recorded ${direction}`);
    }
  } catch (err) {
    setStatus(`Swipe notice: ${err.message}`);
  }
}

function renderPhotoGallery(photos) {
  const gallery = document.getElementById("photo-gallery");
  if (!gallery) return;
  gallery.innerHTML = photos
    .map(
      ph => `
    <div class="photo-item">
      <img src="${API_BASE}${ph.url}" alt="${ph.filename}" />
      <div style="font-size:.75rem; font-weight:700; color:${ph.is_primary ? "var(--primary)" : "var(--muted)"}; margin-bottom:.35rem;">
        ${ph.is_primary ? "★ Primary Avatar" : "Gallery Photo"}
      </div>
      <div style="display:flex; gap:.25rem; justify-content:center;">
        ${!ph.is_primary ? `<button class="btn-outline btn-sm" onclick="setPrimaryPhoto('${ph.id}')">Primary</button>` : ""}
        <button class="btn-outline btn-sm" onclick="deletePhoto('${ph.id}')">Delete</button>
      </div>
    </div>
  `
    )
    .join("");
}

async function uploadPhoto() {
  const fileInput = document.getElementById("photo-file");
  const file = fileInput?.files?.[0];
  if (!file) return setStatus("Please select an image file first");
  const formData = new FormData();
  formData.append("file", file);
  formData.append("make_primary", document.getElementById("photo-primary")?.checked ? "true" : "false");
  setStatus("Uploading photo...");
  try {
    const data = await apiFetch("/api/photos/upload", {
      method: "POST",
      headers: authHeaders(false),
      body: formData,
    });
    currentUser.photos = data.photos;
    updateUserUI();
    fileInput.value = "";
    setStatus("Photo uploaded & saved!");
  } catch (err) {
    setStatus(`Upload error: ${err.message}`);
  }
}

async function setPrimaryPhoto(photoId) {
  try {
    const data = await apiFetch(`/api/photos/${photoId}/primary`, {
      method: "POST",
      headers: authHeaders(true),
    });
    currentUser.photos = data.photos;
    updateUserUI();
    setStatus("Primary avatar updated");
  } catch (err) {
    setStatus(`Error: ${err.message}`);
  }
}

async function deletePhoto(photoId) {
  try {
    const data = await apiFetch(`/api/photos/${photoId}`, {
      method: "DELETE",
      headers: authHeaders(true),
    });
    currentUser.photos = data.photos;
    updateUserUI();
    setStatus("Photo deleted");
  } catch (err) {
    setStatus(`Error: ${err.message}`);
  }
}

async function saveProfile() {
  try {
    const data = await apiFetch("/api/profile/me", {
      method: "PUT",
      headers: authHeaders(true),
      body: JSON.stringify({
        full_name: document.getElementById("prof-name")?.value || null,
        role_title: document.getElementById("prof-role")?.value || null,
        city: document.getElementById("prof-city")?.value || null,
        relationship_intent: document.getElementById("prof-intent")?.value || null,
        bio: document.getElementById("prof-bio")?.value || null,
        interests: (document.getElementById("prof-interests")?.value || "")
          .split(",")
          .map(s => s.trim())
          .filter(Boolean),
      }),
    });
    currentUser = data.user;
    updateUserUI();
    setStatus("Profile updated");
  } catch (err) {
    setStatus(`Profile save error: ${err.message}`);
  }
}

async function loadMatches() {
  try {
    const data = await apiFetch("/api/matches", { headers: authHeaders(true) });
    matches = data.matches || [];
    const countEl = document.getElementById("match-count");
    if (countEl) countEl.textContent = matches.length;
    if (!activeMatchId && matches.length > 0) {
      activeMatchId = matches[0].id;
      connectMatchWebSocket(activeMatchId);
    }
    renderMatchList();
    renderMessages();
  } catch (err) {
    setStatus(`Matches error: ${err.message}`);
  }
}

function renderMatchList() {
  const list = document.getElementById("match-list");
  if (!list) return;
  list.innerHTML = matches.length
    ? ""
    : `<p style="font-size:.85rem; color:var(--muted);">No matches yet. Like or Spark someone in AI Discovery!</p>`;
  matches.forEach(m => {
    const div = document.createElement("div");
    div.className = `match-item ${m.id === activeMatchId ? "active" : ""}`;
    div.onclick = () => {
      activeMatchId = m.id;
      renderMatchList();
      renderMessages();
      connectMatchWebSocket(m.id);
    };
    div.innerHTML = `<div><strong>${m.partner.full_name}</strong> <span style="font-size:.75rem; color:var(--accent);">(${m.ai_score}% AI)</span></div><div style="font-size:.78rem; color:var(--muted);">${m.partner.city}</div>`;
    list.appendChild(div);
  });
}

function renderMessages() {
  const m = matches.find(x => x.id === activeMatchId);
  if (!m) return;
  const chatNameEl = document.getElementById("active-chat-name");
  const remoteLabelEl = document.getElementById("remote-video-label");
  if (chatNameEl) chatNameEl.textContent = `Chat with ${m.partner.full_name}`;
  if (remoteLabelEl) remoteLabelEl.textContent = m.partner.full_name;
  const box = document.getElementById("messages");
  if (!box) return;
  box.innerHTML = (m.messages || [])
    .map(
      msg =>
        `<div class="msg ${currentUser && msg.sender_id === currentUser.id ? "me" : "them"}">${msg.text}</div>`
    )
    .join("");
  box.scrollTop = box.scrollHeight;
}

function connectMatchWebSocket(matchId) {
  if (ws) ws.close();
  try {
    ws = new WebSocket(`${API_BASE.replace(/^http/, "ws")}/ws/matches/${matchId}`);
    ws.onmessage = e => {
      const event = JSON.parse(e.data);
      if (event.type === "chat_message" && event.payload) {
        const m = matches.find(x => x.id === matchId);
        if (m && !m.messages.some(existing => existing.id === event.payload.id)) {
          m.messages.push(event.payload);
          renderMessages();
        }
      }
    };
  } catch {}
}

async function sendMessage(e) {
  e.preventDefault();
  if (!activeMatchId) return;
  const input = document.getElementById("chat-text");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  try {
    const data = await apiFetch(`/api/matches/${activeMatchId}/messages`, {
      method: "POST",
      headers: authHeaders(true),
      body: JSON.stringify({ text }),
    });
    const m = matches.find(x => x.id === activeMatchId);
    if (m && data.message) {
      if (!m.messages.some(existing => existing.id === data.message.id)) {
        m.messages.push(data.message);
      }
      renderMessages();
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "chat_message", payload: data.message }));
      }
    }
  } catch (err) {
    setStatus(`Message error: ${err.message}`);
  }
}

async function startVideoCall() {
  if (!activeMatchId) return setStatus("Select a match first");
  try {
    const session = await apiFetch("/api/video-calls/session", {
      method: "POST",
      headers: authHeaders(true),
      body: JSON.stringify({ match_id: activeMatchId }),
    });
    const panel = document.getElementById("video-panel");
    const titleEl = document.getElementById("video-call-title");
    if (panel) panel.style.display = "block";
    if (titleEl) {
      titleEl.textContent = `Live Video Date (${session.quality} • Room ${session.call_id})`;
    }
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      localStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
      const localVideo = document.getElementById("local-video");
      if (localVideo) localVideo.srcObject = localStream;
    }
    setStatus(`Video call started (${session.quality})`);
  } catch (err) {
    endVideoCall();
    setStatus(`Video Call: ${err.message}`);
  }
}

function endVideoCall() {
  if (localStream) {
    localStream.getTracks().forEach(t => t.stop());
    localStream = null;
  }
  const panel = document.getElementById("video-panel");
  if (panel) panel.style.display = "none";
  setStatus("Video call ended");
}

async function checkoutPlan(plan_tier) {
  const promo_code = document.getElementById("promo-code")?.value.trim() || null;
  try {
    const data = await apiFetch("/api/billing/checkout", {
      method: "POST",
      headers: authHeaders(true),
      body: JSON.stringify({
        plan_tier,
        promo_code,
        callback_url: window.location.origin + window.location.pathname,
      }),
    });

    if (data.authorization_url && data.reference) {
      sessionStorage.setItem("pending_paystack_ref", data.reference);
      setStatus("Redirecting to Paystack checkout...");
      window.location.href = data.authorization_url;
      return;
    }

    if (data.plan_tier) {
      if (currentUser) currentUser.plan_tier = data.plan_tier;
      currentPlan = data.plan || currentPlan;
      updateUserUI();
      renderReceipts(data.receipts || []);
      setStatus(
        `Plan active: ${data.plan?.name || data.plan_tier}${
          data.receipt?.promo_applied ? " (PAIR20 20% discount applied!)" : ""
        }`
      );
    }
  } catch (err) {
    setStatus(`Checkout error: ${err.message}`);
  }
}

async function verifyPendingPaystackPayment() {
  const params = new URLSearchParams(window.location.search);
  const reference =
    params.get("reference") ||
    params.get("trxref") ||
    sessionStorage.getItem("pending_paystack_ref");

  if (!reference) return null;

  setStatus("Verifying Paystack payment...");
  try {
    const data = await apiFetch(
      `/api/billing/paystack/verify/${encodeURIComponent(reference)}`,
      {
        method: "GET",
        headers: authHeaders(true),
      }
    );

    sessionStorage.removeItem("pending_paystack_ref");
    if (params.get("reference") || params.get("trxref")) {
      window.history.replaceState({}, document.title, window.location.pathname);
    }

    await loadMyProfile();
    await loadReceipts();
    const amountLabel = data.receipt
      ? formatReceiptAmount(data.receipt.amount, data.receipt.currency)
      : "";
    setStatus(
      `Payment verified! Upgraded to ${(data.plan_tier || "active").toUpperCase()}${
        amountLabel ? ` (${amountLabel})` : ""
      }`
    );
    return data;
  } catch (err) {
    setStatus(`Payment verification error: ${err.message}`);
    throw err;
  }
}

window.checkoutPlan = checkoutPlan;
window.verifyPendingPaystackPayment = verifyPendingPaystackPayment;

async function loadReceipts() {
  try {
    const data = await apiFetch("/api/billing/receipts", { headers: authHeaders(true) });
    renderReceipts(data.receipts || []);
  } catch {}
}

function renderReceipts(receipts) {
  const box = document.getElementById("receipts-list");
  if (!box) return;
  if (!receipts.length) {
    box.textContent = "No billing receipts yet.";
    return;
  }
  box.innerHTML = receipts
    .map(
      r => `
    <div style="padding:.5rem 0; border-bottom:1px solid var(--border);">
      <strong>${r.invoice_id}</strong> — ${r.plan_name}: <strong>${formatReceiptAmount(r.amount, r.currency)}</strong>
      (${r.status}${r.promo_applied ? ", PAIR20 applied" : ""}) • ${new Date(r.created_at).toLocaleString()}
    </div>
  `
    )
    .join("");
}

document.addEventListener("DOMContentLoaded", async () => {
  document.getElementById("nav-logo")?.addEventListener("click", () => switchView("match-view"));
  document.querySelectorAll("[data-target]").forEach(btn => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-target");
      switchView(target);
      if (target === "match-view") rankCandidates();
      if (target === "chat-view") loadMatches();
      if (target === "profile-view") loadMyProfile();
      if (target === "premium-view") loadReceipts();
    });
  });

  document.getElementById("btn-rank")?.addEventListener("click", rankCandidates);
  document.getElementById("login-form")?.addEventListener("submit", handleLogin);
  document.getElementById("register-form")?.addEventListener("submit", handleRegister);
  await loadMyProfile();
  await verifyPendingPaystackPayment().catch(() => {});
  await rankCandidates();
  await loadMatches();
});
