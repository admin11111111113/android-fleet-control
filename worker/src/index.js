// Cloud backend for android-fleet-control (Cloudflare Worker + Durable Object).
//   POST /fleet/state    {fleet, state}        agent pushes fleet health
//   GET  /fleet/state?fleet=fleet1             dashboard / mobile app reads it
//   POST /fleet/cmd      {fleet|'all', cmd,...} queue a command
//   GET  /fleet/commands?fleet=fleet1          agent takes (and clears) its queue
// One Durable Object holds everything: strongly consistent, no external database.
const CORS = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Methods': 'GET,POST,OPTIONS', 'Access-Control-Allow-Headers': 'Content-Type,Authorization' };
const json = (v, status = 200) => new Response(JSON.stringify(v), { status, headers: { 'Content-Type': 'application/json', ...CORS } });
const FLEET = /^fleet[0-9]{1,2}$/;
const ALLOWED = new Set(['open_url', 'shell', 'screenshot', 'reboot', 'refresh', 'restart_adb', 'reboot_pc']);

export default {
  async fetch(req, env) {
    if (req.method === 'OPTIONS') return new Response(null, { headers: CORS });
    const url = new URL(req.url);
    if (url.pathname === '/health') return new Response('ok');
    if ((req.headers.get('Authorization') || '') !== `Bearer ${env.FLEET_TOKEN}`) return json({ error: 'unauthorized' }, 401);
    const hub = env.HUB.get(env.HUB.idFromName('main'));
    return hub.fetch(req);
  },
};

export class FleetHub {
  constructor(state) { this.storage = state.storage; }

  async fetch(req) {
    const url = new URL(req.url);
    const p = url.pathname;
    let body = {};
    if (req.method === 'POST') { try { body = await req.json(); } catch { return json({ error: 'bad json' }, 400); } }

    if (p === '/fleet/state' && req.method === 'POST') {
      if (!FLEET.test(body.fleet || '')) return json({ error: 'bad fleet' }, 400);
      await this.storage.put(`state:${body.fleet}`, { ...body.state, received: Date.now() });
      return json({ ok: true });
    }
    if (p === '/fleet/state') {
      const f = url.searchParams.get('fleet');
      if (f) return json((await this.storage.get(`state:${f}`)) || {});
      const all = await this.storage.list({ prefix: 'state:' });
      return json(Object.fromEntries([...all].map(([k, v]) => [k.slice(6), v])));
    }
    if (p === '/fleet/cmd' && req.method === 'POST') {
      const { fleet, ...cmd } = body;
      if (!ALLOWED.has(cmd.cmd)) return json({ error: 'unknown command' }, 400);
      const targets = fleet === 'all' ? ['fleet1', 'fleet2'] : [fleet];
      if (!targets.every(f => FLEET.test(f || ''))) return json({ error: 'bad fleet' }, 400);
      for (const f of targets) {
        const q = (await this.storage.get(`q:${f}`)) || [];
        q.push({ ...cmd, queued: Date.now() });
        await this.storage.put(`q:${f}`, q.slice(-50));
      }
      return json({ ok: true, targets });
    }
    if (p === '/fleet/commands') {
      const f = url.searchParams.get('fleet');
      const q = (await this.storage.get(`q:${f}`)) || [];
      if (q.length) await this.storage.delete(`q:${f}`);
      return json({ commands: q });
    }
    return json({ error: 'not found' }, 404);
  }
}
