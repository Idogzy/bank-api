const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => document.querySelectorAll(selector);
let token = sessionStorage.getItem("mario_token");
if (!token) {
  const legacyToken = localStorage.getItem("mario_token");
  if (legacyToken) {
    token = legacyToken;
    sessionStorage.setItem("mario_token", token);
  }
}
localStorage.removeItem("mario_token");
let currentUser = null;
let hiddenBalance = false;
let transactionPage = 1;
let transactionPages = 1;

const money = (value) => `₦${new Intl.NumberFormat("en-NG", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2
}).format(Number(value || 0))}`;

function toast(message, error = false) {
  const el = $("#toast");
  el.textContent = message;
  el.style.background = error ? "#9d4141" : "#13251f";
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), 3200);
}

function element(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = text;
  return node;
}

async function api(path, options = {}) {
  const headers = {"Content-Type": "application/json", ...(options.headers || {})};
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(path, {...options, headers});
  let data = {};
  try { data = await response.json(); } catch {}
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/login")) {
      token = null;
      sessionStorage.removeItem("mario_token");
      showAuth();
    }
    throw Error(data.detail || "Something went wrong");
  }
  return data;
}

function showAuth() {
  $("#auth-view").classList.remove("hidden");
  $("#bank-view").classList.add("hidden");
}

function showBank() {
  $("#auth-view").classList.add("hidden");
  $("#bank-view").classList.remove("hidden");
}

async function loadUser() {
  try {
    currentUser = await api("/me");
    showBank();
    $("#user-name").textContent = currentUser.name;
    $("#first-name").textContent = currentUser.name.split(" ")[0];
    $("#avatar").textContent = currentUser.name[0].toUpperCase();
    $("#account-number").textContent = currentUser.account_num;
    $("#account-status").textContent = currentUser.account_status[0].toUpperCase() + currentUser.account_status.slice(1);
    if (currentUser.status === "admin") $$(".admin-only").forEach((x) => x.classList.remove("hidden"));
    fillProfile();
    await Promise.all([loadData(), loadNotifications(), loadTwoFactor()]);
  } catch (error) {
    showAuth();
  }
}

async function loadData() {
  const balance = await api("/balance");
  $("#balance").textContent = hiddenBalance ? "••••••" : money(balance.balance);
  renderTransactions((await api("/transactions?page=1&page_size=5")).transactions, $("#recent-transactions"));
  await loadTransactions();
}

function renderTransactions(items, container) {
  container.replaceChildren();
  if (!items.length) {
    container.append(element("div", "empty muted", "No transactions yet."));
    return;
  }
  items.forEach((tx) => {
    const credit = ["deposit"].includes(tx.type);
    const label = tx.type[0].toUpperCase() + tx.type.slice(1);
    const item = element("button", "transaction");
    item.dataset.reference = tx.reference;
    const icon = element("div", "tx-icon");
    icon.append(element("i", `icon icon-${credit ? "arrow-down-left" : "arrow-up-right"}`));
    const info = element("div", "transaction-info");
    info.append(element("strong", "", label));
    info.append(element("span", "", `${tx.description || "Account activity"} · ${new Date(tx.date).toLocaleString()}`));
    item.append(icon, info, element("span", `tx-amount ${credit ? "credit" : "debit"}`, `${credit ? "+" : "-"}${money(tx.amount)}`));
    container.append(item);
  });
  container.querySelectorAll("[data-reference]").forEach((item) => {
    item.onclick = () => showTransaction(item.dataset.reference);
  });
}

async function loadTransactions() {
  const params = new URLSearchParams({
    page: transactionPage,
    page_size: 10,
    search: $("#transaction-search").value,
    transaction_type: $("#transaction-type").value,
    date_from: $("#transaction-from").value,
    date_to: $("#transaction-to").value
  });
  const data = await api(`/transactions?${params}`);
  transactionPages = data.pages || 1;
  renderTransactions(data.transactions, $("#all-transactions"));
  $("#transaction-page").textContent = `Page ${data.page} of ${transactionPages} · ${data.total} transactions`;
  $("#previous-page").disabled = transactionPage <= 1;
  $("#next-page").disabled = transactionPage >= transactionPages;
}

async function showTransaction(reference) {
  try {
    const tx = await api(`/transactions/${encodeURIComponent(reference)}`);
    toast(`${tx.type}: ${money(tx.amount)} · ${tx.reference}`);
  } catch (error) { toast(error.message, true); }
}

async function loadNotifications() {
  const data = await api("/notifications");
  $("#notification-dot").classList.toggle("hidden", !data.unread);
  $("#notifications-button").title = data.unread ? `${data.unread} unread notifications` : "Notifications";
  const panel = $("#notifications-panel");
  panel.replaceChildren();
  if (data.notifications.length) {
    data.notifications.forEach((notification) => {
      const item = element("div", `notification-item ${notification.is_read ? "" : "unread"}`);
      item.append(element("strong", "", notification.title), element("span", "", notification.message));
      panel.append(item);
    });
  } else {
    panel.append(element("div", "notification-item", "No notifications yet."));
  }
  $("#notifications-button").onclick = async () => {
    panel.classList.toggle("hidden");
    if (panel.classList.contains("hidden") || !data.unread) return;
    await api("/notifications/read-all", {method: "POST"});
    await loadNotifications();
  };
}

function fillProfile() {
  ["name", "email", "phone", "address"].forEach((key) => {
    const input = $(`#profile-form [name="${key}"]`);
    if (input) input.value = currentUser[key] || "";
  });
}

async function loadBeneficiaries() {
  const data = await api("/beneficiaries");
  const list = $("#beneficiaries-list");
  list.replaceChildren();
  if (!data.beneficiaries.length) {
    list.append(element("p", "muted", "No beneficiaries saved yet."));
    return;
  }
  data.beneficiaries.forEach((beneficiary) => {
    const row = element("div", "beneficiary-row");
    const detail = document.createElement("div");
    detail.append(element("strong", "", beneficiary.nickname));
    detail.append(element("span", "", `${beneficiary.account_name || "Mario Bank account"} · ${beneficiary.account_number}`));
    const remove = element("button", "text-button remove-beneficiary", "Remove");
    remove.dataset.id = beneficiary.id;
    row.append(detail, remove);
    list.append(row);
  });
  list.querySelectorAll(".remove-beneficiary").forEach((button) => {
    button.onclick = async () => {
      try {
        await api(`/beneficiaries/${button.dataset.id}`, {method: "DELETE"});
        toast("Beneficiary removed");
        await loadBeneficiaries();
      } catch (error) { toast(error.message, true); }
    };
  });
}

async function loadTwoFactor() {
  const data = await api("/2fa/status");
  currentUser.two_factor_enabled = data.enabled;
  $("#two-factor-status").textContent = data.enabled ? "Demo 2FA is enabled." : "Demo 2FA is disabled.";
  $("#enable-2fa").classList.toggle("hidden", data.enabled);
  $("#generate-2fa-code").classList.toggle("hidden", !data.enabled);
  $("#disable-2fa").classList.toggle("hidden", !data.enabled);
}

function renderAdmin(users, metrics) {
  const metricItems = [
    ["Customers", metrics.total_users], ["Active", metrics.active_users],
    ["Pending", metrics.pending_users], ["Total balance", money(metrics.total_balance)],
    ["Transactions", metrics.transaction_count], ["Volume", money(metrics.transaction_volume)]
  ];
  const metricsContainer = $("#admin-metrics");
  metricsContainer.replaceChildren();
  metricItems.forEach(([label, value]) => {
    const card = element("article", "stat-card");
    card.append(element("span", "", label), element("strong", "", value));
    metricsContainer.append(card);
  });
  const usersContainer = $("#admin-users");
  usersContainer.replaceChildren();
  const header = element("div", "admin-row header");
  ["Customer", "Account", "Status", "Action"].forEach((label) => header.append(element("span", "", label)));
  usersContainer.append(header);
  users.forEach((user) => {
    const row = element("div", "admin-row");
    const customer = document.createElement("span");
    customer.append(element("strong", "", user.name), document.createElement("br"));
    customer.append(element("small", "", `@${user.username}`));
    row.append(customer, element("span", "", user.account_num), element("span", "", user.account_status));
    const select = document.createElement("select");
    select.dataset.user = user.username;
    ["active", "pending", "suspended"].forEach((value) => {
      const option = element("option", "", value);
      select.append(option);
    });
    select.value = user.account_status;
    row.append(select);
    usersContainer.append(row);
  });
  $$("[data-user]").forEach((select) => {
    select.onchange = async () => {
      try {
        await api(`/admin/accounts/${encodeURIComponent(select.dataset.user)}/status`, {
          method: "POST", body: JSON.stringify({status: select.value})
        });
        toast("Account status updated");
        await loadAdmin();
      } catch (error) { toast(error.message, true); }
    };
  });
}

async function loadAdmin() {
  try { renderAdmin((await api("/admin/users")).users, await api("/admin/metrics")); }
  catch (error) { toast(error.message, true); }
}

$$("[data-auth]").forEach((button) => button.onclick = () => {
  $$("[data-auth]").forEach((item) => item.classList.toggle("active", item === button));
  $("#login-form").classList.toggle("hidden", button.dataset.auth !== "login");
  $("#register-form").classList.toggle("hidden", button.dataset.auth !== "register");
});

$("#login-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const data = await api("/login", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    token = data.token;
    sessionStorage.setItem("mario_token", token);
    event.target.reset();
    toast("Welcome back");
    await loadUser();
  } catch (error) {
    event.target.elements.pin.value = "";
    event.target.elements.otp.value = "";
    toast(error.message, true);
  }
};

$("#register-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const data = await api("/register", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    toast(`Account ${data.account_num} created. Your PIN is ${data.pin}`);
    event.target.reset();
    $(".tab[data-auth=login]").click();
  } catch (error) { toast(error.message, true); }
};

function openPage(page) {
  $$(".page").forEach((item) => item.classList.add("hidden"));
  $(`#page-${page}`).classList.remove("hidden");
  $$(".nav-item[data-page]").forEach((item) => item.classList.toggle("active", item.dataset.page === page));
  $("#page-title").textContent = page === "overview" ? "Good morning" : page[0].toUpperCase() + page.slice(1);
  if (page === "activity") loadTransactions();
  if (page === "beneficiaries") loadBeneficiaries();
  if (page === "admin") loadAdmin();
}

$$(".nav-item[data-page],.welcome-row [data-page]").forEach((button) => button.onclick = () => openPage(button.dataset.page));

$("#transfer-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("/transfer", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    toast("Transfer completed successfully");
    event.target.reset();
    await loadData();
    openPage("overview");
  } catch (error) { toast(error.message, true); }
};

$("#profile-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    currentUser = await api("/me", {method: "PATCH", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    $("#user-name").textContent = currentUser.name;
    $("#first-name").textContent = currentUser.name.split(" ")[0];
    $("#avatar").textContent = currentUser.name[0].toUpperCase();
    toast("Profile updated");
  } catch (error) { toast(error.message, true); }
};

$("#pin-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("/change-pin", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    toast("PIN updated. Please sign in again.");
    token = null; sessionStorage.removeItem("mario_token"); showAuth();
  } catch (error) { toast(error.message, true); }
};

$("#beneficiary-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("/beneficiaries", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(event.target)))});
    event.target.reset(); toast("Beneficiary added"); await loadBeneficiaries();
  } catch (error) { toast(error.message, true); }
};

$("#enable-2fa").onclick = async () => {
  try {
    const data = await api("/2fa/enable", {method: "POST"});
    $("#two-factor-confirm").classList.remove("hidden");
    $("#two-factor-code").value = "";
    toast(data.message);
  } catch (error) { toast(error.message, true); }
};

$("#generate-2fa-code").onclick = async () => {
  try {
    const data = await api("/2fa/enable", {method: "POST"});
    toast(data.message);
  } catch (error) { toast(error.message, true); }
};

$("#confirm-2fa").onclick = async () => {
  try {
    await api("/2fa/confirm", {method: "POST", body: JSON.stringify({code: $("#two-factor-code").value})});
    $("#two-factor-code").value = "";
    $("#two-factor-confirm").classList.add("hidden"); toast("Email 2FA enabled"); await loadTwoFactor();
  } catch (error) { toast(error.message, true); }
};

$("#disable-2fa").onclick = async () => {
  const pin = prompt("Enter your PIN to disable 2FA:");
  if (!pin) return;
  try {
    await api("/2fa/disable", {method: "POST", body: JSON.stringify({pin})});
    toast("2FA disabled"); await loadTwoFactor();
  } catch (error) { toast(error.message, true); }
};

$("#filter-transactions").onclick = () => { transactionPage = 1; loadTransactions(); };
$("#previous-page").onclick = () => { if (transactionPage > 1) { transactionPage--; loadTransactions(); } };
$("#next-page").onclick = () => { if (transactionPage < transactionPages) { transactionPage++; loadTransactions(); } };

async function download(path) {
  try {
    const response = await fetch(path, {headers: token ? {Authorization: `Bearer ${token}`} : {}});
    if (!response.ok) throw Error("Download failed");
    const blob = await response.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1] || "download.csv";
    document.body.appendChild(link); link.click(); link.remove(); URL.revokeObjectURL(link.href);
  } catch (error) { toast(error.message, true); }
}

$("#export-transactions").onclick = () => download(`/transactions/export?${new URLSearchParams({
  search: $("#transaction-search").value, transaction_type: $("#transaction-type").value,
  date_from: $("#transaction-from").value, date_to: $("#transaction-to").value
})}`);
$("#download-statement").onclick = () => download(`/statement?date_from=${$("#transaction-from").value}&date_to=${$("#transaction-to").value}`);
$("#toggle-balance").onclick = () => {
  hiddenBalance = !hiddenBalance;
  $("#balance").textContent = hiddenBalance ? "••••••" : money(currentUser.balance);
};
$("#copy-account").onclick = () => navigator.clipboard.writeText(currentUser.account_num).then(() => toast("Account number copied"));
$("#menu").onclick = () => $(".sidebar").classList.toggle("open");
$("#date").textContent = new Intl.DateTimeFormat("en-US", {
  weekday: "long", month: "long", day: "numeric", year: "numeric"
}).format(new Date());
$("#logout").onclick = async () => {
  try { await api("/logout", {method: "POST"}); } catch {}
  token = null; sessionStorage.removeItem("mario_token"); showAuth(); toast("You have been signed out");
};

if (token) loadUser(); else showAuth();
