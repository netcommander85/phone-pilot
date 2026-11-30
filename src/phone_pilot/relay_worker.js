// phone-pilot relay: a permanent HTTPS address for the phone.
//
// Claude's connector POSTs MCP requests to /<CONNECTOR_TOKEN>/mcp. The phone keeps one
// WebSocket open to /<AGENT_TOKEN>/agent. The Durable Object passes each request down the
// WebSocket and returns the phone's answer. Everything else is a 404.
//
// The phone (Termux) deploys this file to the user's own Cloudflare account with
// `phone-pilot relay setup`; both tokens are Worker secrets generated on the phone.

import { DurableObject } from "cloudflare:workers";

const REPLY_TIMEOUT_MS = 230_000; // claude.ai gives a tool call 240 s
const STALE_MS = 75_000; // the phone pings every 25 s; three missed pings means it's gone
const JSON_HEADERS = { "content-type": "application/json", "cache-control": "no-store" };

async function sameSecret(given, expected) {
  if (!given || !expected) return false;
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(given)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

function notFound() {
  return new Response('{"error":"not found"}', { status: 404, headers: JSON_HEADERS });
}

export default {
  async fetch(request, env) {
    const parts = new URL(request.url).pathname.split("/").filter(Boolean);
    if (parts.length !== 2) return notFound();
    const [token, kind] = parts;
    const allowed =
      (kind === "mcp" && (await sameSecret(token, env.CONNECTOR_TOKEN))) ||
      (kind === "agent" && (await sameSecret(token, env.AGENT_TOKEN)));
    if (!allowed) return notFound();
    const relay = env.RELAY.get(env.RELAY.idFromName("phone"));
    return relay.fetch(new Request(`https://relay/${kind}`, request));
  },
};

export class PhoneRelay extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.pending = new Map();
    // The phone sends "ping" every 30 s; the runtime answers without waking this object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async fetch(request) {
    const kind = new URL(request.url).pathname.slice(1);
    if (kind === "agent") return this.acceptPhone(request);
    if (request.method === "GET" || request.method === "HEAD") {
      return new Response('{"error":"use POST"}', { status: 405, headers: { ...JSON_HEADERS, allow: "POST, DELETE" } });
    }
    if (request.method === "DELETE") return new Response(null, { status: 200 });
    if (request.method !== "POST") return new Response(null, { status: 405 });
    return this.forward(await request.text());
  }

  acceptPhone(request) {
    if (request.headers.get("upgrade")?.toLowerCase() !== "websocket") {
      return new Response("expected a WebSocket", { status: 426 });
    }
    for (const old of this.ctx.getWebSockets()) {
      try { old.close(4000, "replaced by a newer connection"); } catch {}
    }
    const [client, server] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(server);
    server.serializeAttachment({ seen: Date.now() });
    return new Response(null, { status: 101, webSocket: client });
  }

  async forward(body) {
    let message;
    try {
      message = JSON.parse(body);
    } catch {
      return Response.json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "invalid JSON" } }, { status: 400 });
    }
    const phone = this.livePhone();
    if (!phone) return this.offline(message);

    const id = crypto.randomUUID();
    const reply = new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        resolve(null);
      }, REPLY_TIMEOUT_MS);
      this.pending.set(id, { resolve, timer, ws: phone });
    });
    try {
      phone.send(JSON.stringify({ id, body }));
    } catch {
      this.pending.delete(id);
      return this.offline(message);
    }
    const answer = await reply;
    if (answer?.closed) return this.offline(message); // the phone dropped mid-request
    if (!answer) return this.rpcError(message, "Your phone didn't answer in time. Is phone-pilot still running in Termux?");
    if (!answer.body) return new Response(null, { status: answer.status || 202 });
    return new Response(answer.body, { status: answer.status || 200, headers: JSON_HEADERS });
  }

  // The newest connection that has shown signs of life recently. A phone that vanished without
  // closing (Wi-Fi gone, process killed) stops pinging; requests then get a quick "offline"
  // answer instead of hanging until the timeout.
  livePhone() {
    const now = Date.now();
    const staleMs = Number(this.env.STALE_MS) || STALE_MS;
    let live = null;
    for (const ws of this.ctx.getWebSockets()) {
      const seen = Math.max(
        ws.deserializeAttachment()?.seen || 0,
        this.ctx.getWebSocketAutoResponseTimestamp(ws)?.getTime() || 0,
      );
      if (now - seen < staleMs) live = ws;
      else try { ws.close(4002, "no pings"); } catch {}
    }
    return live;
  }

  // While the phone is away, answer the handshake from the last-known description so Claude
  // still sees the tools, and turn tool calls into an explanation it can pass on.
  async offline(message) {
    const hello = (await this.ctx.storage.get("hello")) || null;
    const reason =
      "Your phone isn't connected to the relay right now. On the phone: turn on Wi-Fi and Wireless " +
      "debugging, open Termux and run `phone-pilot start`.";
    const answer = async (m) => {
      if (!m || typeof m !== "object" || !("id" in m)) return null;
      if (m.method === "initialize" && hello?.initialize) {
        const wanted = m.params?.protocolVersion;
        const versions = hello.versions || [];
        const protocolVersion = versions.includes(wanted) ? wanted : versions[0] || hello.initialize.protocolVersion;
        return { jsonrpc: "2.0", id: m.id, result: { ...hello.initialize, protocolVersion } };
      }
      if (m.method === "tools/list" && hello?.tools) return { jsonrpc: "2.0", id: m.id, result: hello.tools };
      if (m.method === "ping") return { jsonrpc: "2.0", id: m.id, result: {} };
      if (m.method === "tools/call") {
        return { jsonrpc: "2.0", id: m.id, result: { content: [{ type: "text", text: reason }], isError: true } };
      }
      return { jsonrpc: "2.0", id: m.id, error: { code: -32000, message: reason } };
    };
    const out = Array.isArray(message) ? (await Promise.all(message.map(answer))).filter(Boolean) : await answer(message);
    if (!out || (Array.isArray(out) && !out.length)) return new Response(null, { status: 202 });
    return new Response(JSON.stringify(out), { status: 200, headers: JSON_HEADERS });
  }

  rpcError(message, text) {
    const id = message && typeof message === "object" && !Array.isArray(message) ? message.id ?? null : null;
    return Response.json({ jsonrpc: "2.0", id, error: { code: -32001, message: text } }, { headers: JSON_HEADERS });
  }

  async webSocketMessage(ws, data) {
    if (typeof data !== "string") return;
    ws.serializeAttachment({ seen: Date.now() });
    let msg;
    try {
      msg = JSON.parse(data);
    } catch {
      return;
    }
    if (msg.type === "hello") {
      await this.ctx.storage.put("hello", {
        initialize: msg.initialize,
        tools: msg.tools,
        versions: msg.versions,
        at: Date.now(),
      });
      ws.send(JSON.stringify({ type: "welcome" }));
      return;
    }
    const waiting = this.pending.get(msg.id);
    if (waiting) {
      clearTimeout(waiting.timer);
      this.pending.delete(msg.id);
      waiting.resolve(msg);
    }
  }

  failPending(ws) {
    for (const [id, waiting] of this.pending) {
      if (waiting.ws === ws) {
        clearTimeout(waiting.timer);
        this.pending.delete(id);
        waiting.resolve({ closed: true });
      }
    }
  }

  async webSocketClose(ws, code, reason) {
    this.failPending(ws);
    try { ws.close(code === 1005 || code === 1006 ? 1000 : code, reason); } catch {}
  }

  async webSocketError(ws) {
    this.failPending(ws);
    try { ws.close(1011, "error"); } catch {}
  }
}
