import { spawn } from "node:child_process";
import { once } from "node:events";
import { test, expect } from "playwright/test";

test("the outer identity survives hostile script and relative navigation", async ({ page }) => {
  const server = spawn("python3", ["-u", "-c", `
from pathlib import Path
from tempfile import TemporaryDirectory
from tests.control_plane.test_share_public import Env, f
with TemporaryDirectory() as temp:
    e = Env(Path(temp), files={
        "index.html": b"""<body><a href="next.html">Go</a><script>
        try { parent.document.body.remove() } catch { document.body.dataset.blocked='yes' }
        </script></body>""",
        "next.html": b'<body><a href="notes.txt">Notes</a></body>',
        "notes.txt": b"Sibling content",
    }, state_extra={"shared_by": "Alice"})
    print(f"http://127.0.0.1:{e.port}" + f("index.html"))
    try:
        input()
    finally:
        e.close()
`], { stdio: ["pipe", "pipe", "inherit"] });
  try {
    const [data] = await Promise.race([
      once(server.stdout, "data"),
      once(server, "exit").then(() => { throw Error("share server exited before startup"); }),
    ]);
    const url = data.toString().trim();
    await page.goto(url);
    const content = page.frameLocator("iframe");
    await expect(content.locator("body")).toHaveAttribute("data-blocked", "yes");
    await content.getByText("Go").click();
    await content.getByText("Notes").click();
    await expect(content.getByText("Sibling content")).toBeVisible();
    await expect(page.locator("[data-herdr-shared-by]")).toContainText("Alice");
    expect(page.url()).toBe(url);
  } finally {
    server.stdin.end("\n");
  }
});
