/**
 * Free-tier Cloudflare Worker that reliably triggers GitHub Actions `workflow_dispatch`
 * on an exact cron schedule (bypassing GitHub Actions' unreliable `on: schedule` queue).
 *
 * Required Wrangler secret:
 *   GITHUB_TOKEN  - Fine-grained GitHub PAT with Actions: Read and write permission on this repo.
 *
 * Required Wrangler vars (configured in wrangler.toml):
 *   GITHUB_OWNER, GITHUB_REPO, WORKFLOW_FILE, GITHUB_REF
 */

async function triggerWorkflow(env) {
  const owner = env.GITHUB_OWNER;
  const repo = env.GITHUB_REPO;
  const workflow = env.WORKFLOW_FILE || "fb_to_discord.yml";
  const ref = env.GITHUB_REF || "main";

  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${workflow}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "fb-discord-feed-scheduler",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref }),
  });

  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`GitHub dispatch failed (${resp.status}): ${body}`);
  }
  return resp.status;
}

export default {
  async scheduled(_controller, env, ctx) {
    ctx.waitUntil(
      triggerWorkflow(env).then((status) => {
        console.log(`Triggered ${env.WORKFLOW_FILE} (HTTP ${status})`);
      })
    );
  },

  async fetch(_request, _env) {
    return new Response("fb-discord-feed scheduler is active.", { status: 200 });
  },
};
