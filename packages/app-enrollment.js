// An address book only. The gateway checks the device independently.
export function mountEnrollment(container, client) {
  container.innerHTML = `<details class="hd-card" style="overflow-wrap:anywhere;min-width:0">
    <summary>Connect the HerdR app</summary>
    <p>Connect to Tailscale, then scan a code in HerdR or open a setup link on this device.
    Confirm the computer names in the app. Typing requires separate gateway approval.</p>
    <button type="button" class="hd-btn">Show enrollment codes</button>
    <div role="status"></div><div data-codes></div>
  </details>`;
  const button = container.querySelector("button");
  const status = container.querySelector("[role=status]");
  const panel = container.querySelector("[data-codes]");
  const details = container.querySelector("details");
  let generation = 0;
  details.ontoggle = () => {
    if (!details.open) {
      generation++;
      panel.replaceChildren();
      button.textContent = "Show enrollment codes";
      status.textContent = "";
      button.disabled = false;
    }
  };
  button.onclick = async () => {
    const current = ++generation;
    panel.replaceChildren();
    button.disabled = true;
    status.textContent = "Checking available computers…";
    try {
      const { codes } = await client.request("/api/v1/app-enrollment", {
        method: "POST",
        body: {},
      });
      if (current !== generation || !container.isConnected) return;
      if (!codes.length) {
        status.textContent =
          "No gateways available. Start a terminal gateway and refresh, or ask the operator to configure an address.";
        return;
      }
      const select = document.createElement("select");
      select.style.maxWidth = "100%";
      select.setAttribute("aria-label", "Computer to connect");
      codes.forEach(({ label }, index) =>
        select.add(new Option(label, String(index))),
      );
      const image = document.createElement("img");
      image.style.cssText =
        "display:block;width:min(100%,320px);height:auto;margin:16px 0;image-rendering:pixelated";
      const link = document.createElement("a");
      link.textContent = "Open in HerdR";
      const input = document.createElement("input");
      input.readOnly = true;
      input.setAttribute("aria-label", "Setup link");
      input.style.cssText =
        "display:block;width:min(100%,32rem);margin:12px 0;box-sizing:border-box";
      const copy = document.createElement("button");
      copy.type = "button";
      copy.className = "hd-btn hd-btn--secondary";
      copy.textContent = "Copy setup link";
      copy.onclick = async () => {
        try {
          await navigator.clipboard.writeText(input.value);
          status.textContent = "Setup link copied.";
        } catch {
          input.select();
          status.textContent = "Copy the selected link manually.";
        }
      };
      select.onchange = () => {
        const item = codes[select.selectedIndex];
        status.textContent = "";
        image.alt = "HerdR enrollment code for " + item.label;
        image.src = item.qr;
        link.href = input.value = item.link;
      };
      panel.append(select, image, link, input, copy);
      select.onchange();
      button.textContent = "Refresh enrollment codes";
    } catch (error) {
      if (current === generation)
        status.textContent = [401, 403].includes(error.status)
          ? "An operator account is required to display codes."
          : "Could not load codes. Check the terminal gateway configuration and try again.";
    } finally {
      if (current === generation) button.disabled = false;
    }
  };
}
