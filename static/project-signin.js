(() => {
  const account = document.querySelector("[data-project-account]");
  if (!account) return;

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) window.location.reload();
  });

  const passkeys = window.chirp?.passkeys;
  if (!passkeys?.isSupported()) return;

  const status = account.querySelector("[data-passkey-status]");
  const endpoints = "/projects/account/passkeys";
  async function post(path, data = {}) {
    const response = await fetch(`${endpoints}/${path}`, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": account.dataset.csrf
      },
      body: JSON.stringify(data)
    });
    if (!response.ok) {
      const error = new Error("Passkey request failed");
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  for (const button of account.querySelectorAll("[data-passkey]")) {
    button.hidden = false;
    button.addEventListener("click", async () => {
      const action = button.dataset.passkey;
      button.disabled = true;
      status.textContent = "Waiting for your passkey…";
      try {
        const options = await post(`${action}/begin`);
        const credential = action === "register"
          ? await passkeys.register(options)
          : await passkeys.authenticate(options);
        await post(`${action}/finish`, credential);
        window.location.replace("/projects/account");
      } catch (error) {
        if (error.passkeyReason === "cancelled") {
          status.textContent = "Passkey request cancelled.";
        } else if (error.passkeyReason === "duplicate") {
          status.textContent = "This passkey is already on your device.";
        } else if (error.status === 429) {
          status.textContent = "Too many attempts. Try again shortly.";
        } else if (error.status === 403) {
          status.textContent = "Refresh this page and sign in with GitHub if needed.";
        } else {
          status.textContent = "Passkey could not be verified. Try again or use GitHub.";
        }
        button.disabled = false;
      }
    });
  }
})();
