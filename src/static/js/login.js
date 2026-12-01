/**
 * Login page: sign in, or create the first account on a fresh install.
 *
 * The session lives in an HttpOnly cookie set by the server; this script never
 * sees or stores credentials beyond the form submission.
 */

import { ApiClient, ApiError } from "./api.js";

/**
 * Query parameters that must never stay in the address bar (history, logs,
 * Referer): a login form submitted before this script ran could put them there.
 * `error` is the login page's own status code and is not forwarded either.
 */
const SENSITIVE_PARAMS = new Set([
  "username", "password", "password-confirm", "password_confirm", "current_password", "new_password",
]);

/** Return `search` without credential parameters (and without `error` when asked). */
export function stripCredentials(search = "", { dropError = false } = {}) {
  const params = new URLSearchParams(search || "");
  for (const key of [...params.keys()]) {
    const lower = key.toLowerCase();
    if (SENSITIVE_PARAMS.has(lower) || (dropError && lower === "error")) params.delete(key);
  }
  const query = params.toString();
  return query ? `?${query}` : "";
}

/** Where to go after signing in: the dashboard, keeping shared-link parameters. */
export function dashboardUrl(search = "") {
  return `./${stripCredentials(search, { dropError: true })}`;
}

const ERROR_MESSAGES = {
  invalid: "Invalid username or password.",
  throttled: "Too many failed login attempts. Try again later.",
  unavailable: "The server cannot check passwords right now. Try again later.",
};

/** Message for the `?error=` code set by the server-side form fallback. */
export function loginErrorMessage(search = "") {
  const code = new URLSearchParams(search || "").get("error");
  return code ? ERROR_MESSAGES[code] || "Sign-in failed." : "";
}

/**
 * Validate the form before sending it.
 * @returns {string|null} error message, or null when valid
 */
export function validateCredentials({ username, password, confirm }, setup) {
  if (!username.trim()) return "Enter your username.";
  if (!password) return "Enter your password.";
  if (setup) {
    if (password.length < 8) return "The password must be at least 8 characters long.";
    if (password !== confirm) return "The passwords do not match.";
  }
  return null;
}

function setupLoginPage() {
  const $ = (selector) => document.querySelector(selector);
  const api = new ApiClient({ onUnauthorized: () => {} });
  const form = $("#login-form");
  const feedback = $("#login-feedback");
  const button = $("#login-button");
  const label = $("#login-button-label");
  const username = $("#username");
  const password = $("#password");
  const confirm = $("#password-confirm");
  let setup = false;

  // Never leave credentials in the address bar / history, even if they got there.
  const initialSearch = location.search;
  const errorMessage = loginErrorMessage(initialSearch);
  const cleanSearch = stripCredentials(initialSearch, { dropError: true });
  if (cleanSearch !== initialSearch) history.replaceState(null, "", location.pathname + cleanSearch);
  if (errorMessage) feedback.textContent = errorMessage;

  function goToDashboard() {
    location.replace(dashboardUrl(location.search));
  }

  function setMode(isSetup) {
    setup = isSetup;
    $("#auth-heading").textContent = isSetup ? "Create your account" : "Sign in";
    $("#auth-intro").hidden = !isSetup;
    $("#confirm-field").hidden = !isSetup;
    label.textContent = isSetup ? "Create account" : "Sign in";
    password.autocomplete = isSetup ? "new-password" : "current-password";
  }

  api
    .authStatus()
    .then((status) => {
      if (status.authenticated) goToDashboard();
      else setMode(Boolean(status.setup_required));
    })
    .catch((err) => {
      feedback.textContent = err instanceof ApiError ? err.message : "Cannot reach the server.";
    });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = { username: username.value, password: password.value, confirm: confirm.value };
    const problem = validateCredentials(values, setup);
    if (problem) {
      feedback.textContent = problem;
      return;
    }
    feedback.textContent = "";
    form.classList.add("is-loading");
    button.disabled = true;
    try {
      if (setup) await api.setup(values.username.trim(), values.password);
      else await api.login(values.username.trim(), values.password);
      goToDashboard();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) setMode(false); // someone else finished setup
      feedback.textContent = err instanceof ApiError ? err.message : "Sign-in failed.";
      password.value = "";
      confirm.value = "";
      password.focus();
    } finally {
      form.classList.remove("is-loading");
      button.disabled = false;
    }
  });

  username.focus();
}

if (typeof document !== "undefined" && document.querySelector("#login-form")) {
  setupLoginPage();
}
