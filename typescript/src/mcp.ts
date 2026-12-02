import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { CfWorkerJsonSchemaValidator } from "@modelcontextprotocol/sdk/validation/cfworker";
import { z } from "zod";
import { filterShortlist, getCatalog, recommend, searchAll } from "./catalog";
import { assertModelAllowed, callOpenRouter, sanitizeChatBody, upstreamError } from "./openrouter";

/**
 * Every tool has a typed inputSchema AND outputSchema and returns `structuredContent`,
 * so Cloudflare Code Mode can turn them into a typed TypeScript API the LLM writes code against.
 */

const modality = z.enum(["text", "image", "file", "audio", "video"]);

const modelSummary = z.object({
  id: z.string(),
  name: z.string(),
  role: z.string(),
  tier: z.string(),
  input_modalities: z.array(z.string()),
  output_modalities: z.array(z.string()),
  context_length: z.number().nullable(),
  input_per_mtok: z.number().nullable().describe("USD per 1M input tokens"),
  output_per_mtok: z.number().nullable().describe("USD per 1M output tokens"),
  throughput_tps_median: z.number().nullable().describe("Median tokens/sec over last 30m (OpenRouter)"),
  tools: z.boolean(),
  reasoning: z.boolean(),
  strengths: z.array(z.string()),
  weaknesses: z.array(z.string()),
});

const json = <T extends Record<string, unknown>>(data: T) => ({
  content: [{ type: "text" as const, text: JSON.stringify(data) }],
  structuredContent: data,
});

export function buildMcpServer(env: Env, ctx: WaitUntil, keyHash: string) {
  const server = new McpServer(
    { name: "openrouter-model-router", version: "0.1.0" },
    {
      jsonSchemaValidator: new CfWorkerJsonSchemaValidator(),
      instructions:
        "Model router over OpenRouter. Use list_models / recommend_model to pick a model, get_model for full details " +
        "(per-provider speed and pricing), search_all_models for the full catalog, and chat to call a model.",
    },
  );

  server.registerTool(
    "list_models",
    {
      title: "List shortlisted models",
      description:
        "List the curated shortlist with live pricing (USD per 1M tokens), modalities, context length, tokens/sec and strengths/weaknesses.",
      inputSchema: {
        input_modality: modality.optional().describe("Only models that accept this input"),
        output_modality: modality.optional().describe("Only models that produce this output"),
        tier: z.enum(["frontier", "balanced", "budget", "free", "media", "router"]).optional(),
        min_context: z.number().int().positive().optional(),
        max_input_price: z.number().nonnegative().optional().describe("Max USD per 1M input tokens"),
        max_output_price: z.number().nonnegative().optional().describe("Max USD per 1M output tokens"),
        require_tools: z.boolean().optional(),
        sort: z.enum(["price", "speed", "context", "none"]).optional(),
        limit: z.number().int().min(1).max(50).optional(),
      },
      outputSchema: { updated_at: z.string(), models: z.array(modelSummary) },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    async (args) => {
      const c = await getCatalog(env, ctx);
      const models = filterShortlist(c.shortlist, args).map((m) => ({
        id: m.id,
        name: m.name,
        role: m.role,
        tier: m.tier,
        input_modalities: m.input_modalities,
        output_modalities: m.output_modalities,
        context_length: m.context_length,
        input_per_mtok: m.pricing.input_per_mtok,
        output_per_mtok: m.pricing.output_per_mtok,
        throughput_tps_median: m.speed.throughput_tps_median,
        tools: m.capabilities.tools,
        reasoning: m.capabilities.reasoning,
        strengths: m.strengths,
        weaknesses: m.weaknesses,
      }));
      return json({ updated_at: c.updated_at, models });
    },
  );

  server.registerTool(
    "get_model",
    {
      title: "Get model details",
      description: "Full details for one model: description, pricing, capabilities, and per-provider throughput/latency/uptime.",
      inputSchema: { id: z.string().describe("OpenRouter model id, e.g. anthropic/claude-sonnet-5.5") },
      outputSchema: { found: z.boolean(), model: z.record(z.string(), z.unknown()).nullable() },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    async ({ id }) => {
      const c = await getCatalog(env, ctx);
      const full = c.shortlist.find((m) => m.id === id);
      if (full) return json({ found: true, model: full as unknown as Record<string, unknown> });
      const compact = c.all.find((m) => m.id === id);
      return json({ found: !!compact, model: (compact ?? null) as Record<string, unknown> | null });
    },
  );

  server.registerTool(
    "search_all_models",
    {
      title: "Search full OpenRouter catalog",
      description: "Search all models on OpenRouter (hundreds) by name/id and filters. Returns compact entries.",
      inputSchema: {
        query: z.string().max(100).default("").describe("Space-separated terms matched against id and name"),
        input_modality: modality.optional(),
        output_modality: modality.optional(),
        min_context: z.number().int().positive().optional(),
        max_input_price: z.number().nonnegative().optional(),
        max_output_price: z.number().nonnegative().optional(),
        require_tools: z.boolean().optional(),
        sort: z.enum(["price", "context", "newest", "none"]).optional(),
        limit: z.number().int().min(1).max(100).optional(),
      },
      outputSchema: {
        total_models: z.number(),
        results: z.array(
          z.object({
            id: z.string(),
            name: z.string(),
            input_modalities: z.array(z.string()),
            output_modalities: z.array(z.string()),
            context_length: z.number().nullable(),
            input_per_mtok: z.number().nullable(),
            output_per_mtok: z.number().nullable(),
            tools: z.boolean(),
            reasoning: z.boolean(),
            created: z.number(),
          }),
        ),
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    async ({ query, ...f }) => {
      const c = await getCatalog(env, ctx);
      return json({ total_models: c.total_models, results: searchAll(c.all, query ?? "", f) });
    },
  );

  server.registerTool(
    "recommend_model",
    {
      title: "Recommend a model",
      description: "Rank shortlisted models for a job given required modalities, budget, context and priority.",
      inputSchema: {
        input_modalities: z.array(modality).optional(),
        output_modalities: z.array(modality).optional(),
        min_context: z.number().int().positive().optional(),
        max_blended_price_per_mtok: z.number().nonnegative().optional().describe("USD/1M tokens, 3:1 input:output blend"),
        require_tools: z.boolean().optional(),
        priority: z.enum(["cheapest", "fastest", "most_capable", "balanced"]).optional(),
        limit: z.number().int().min(1).max(20).optional(),
      },
      outputSchema: {
        recommendations: z.array(
          z.object({
            id: z.string(),
            name: z.string(),
            score: z.number(),
            role: z.string(),
            tier: z.string(),
            input_per_mtok: z.number().nullable(),
            output_per_mtok: z.number().nullable(),
            throughput_tps_median: z.number().nullable(),
            context_length: z.number().nullable(),
            strengths: z.array(z.string()),
            weaknesses: z.array(z.string()),
          }),
        ),
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    async (args) => {
      const c = await getCatalog(env, ctx);
      return json({ recommendations: recommend(c.shortlist, args) });
    },
  );

  server.registerTool(
    "chat",
    {
      title: "Call a model",
      description: "Send a chat completion to a model via OpenRouter. Costs credits. Non-streaming.",
      inputSchema: {
        model: z.string().describe("Model id from list_models"),
        messages: z
          .array(
            z.object({
              role: z.enum(["system", "user", "assistant"]),
              content: z.union([z.string(), z.array(z.record(z.string(), z.unknown()))]),
            }),
          )
          .min(1)
          .max(200),
        max_tokens: z.number().int().positive().optional(),
        temperature: z.number().min(0).max(2).optional(),
        reasoning_effort: z.enum(["low", "medium", "high"]).optional(),
        response_format: z.record(z.string(), z.unknown()).optional().describe("e.g. {type:'json_object'}"),
      },
      outputSchema: {
        model: z.string(),
        text: z.string(),
        images: z.array(z.string()).describe("Generated image URLs / data URLs (image models)"),
        finish_reason: z.string().nullable(),
        usage: z.record(z.string(), z.unknown()).nullable(),
      },
      annotations: { readOnlyHint: false, openWorldHint: true },
    },
    async ({ reasoning_effort, ...args }) => {
      await assertModelAllowed(env, args.model, ctx);
      const body = sanitizeChatBody(
        env,
        { ...args, ...(reasoning_effort ? { reasoning: { effort: reasoning_effort } } : {}), stream: false },
        keyHash,
      );
      const res = await callOpenRouter(env, body);
      if (!res.ok) {
        const err = await upstreamError(res);
        return { isError: true, content: [{ type: "text" as const, text: err.message }] };
      }
      const data = (await res.json()) as {
        model?: string;
        choices?: { message?: { content?: unknown; images?: { image_url?: { url?: string } }[] }; finish_reason?: string }[];
        usage?: Record<string, unknown>;
      };
      const choice = data.choices?.[0];
      const content = choice?.message?.content;
      const text = typeof content === "string" ? content : Array.isArray(content) ? JSON.stringify(content) : "";
      const images = (choice?.message?.images ?? []).map((i) => i.image_url?.url).filter((u): u is string => !!u);
      return json({
        model: data.model ?? args.model,
        text,
        images,
        finish_reason: choice?.finish_reason ?? null,
        usage: data.usage ?? null,
      });
    },
  );

  server.registerTool(
    "delegate",
    {
      title: "Delegate a light task to a cheaper model",
      description:
        "Offload computationally light work to a cheap OpenRouter model instead of doing it yourself: summarising, " +
        "extracting fields, classifying, translating, reformatting, drafting boilerplate or docs, writing simple tests, " +
        "first-pass review. Include ALL needed context in `context` (the model can't see your conversation). " +
        "Check the result before relying on it. Omit `model` to use the configured default.",
      inputSchema: {
        task: z.string().min(1).max(20_000).describe("Clear instruction for the model"),
        context: z.string().max(400_000).optional().describe("Text/code the model needs"),
        model: z.string().optional().describe("Model id from list_models; default if omitted"),
        max_tokens: z.number().int().positive().optional(),
        json_output: z.boolean().optional().describe("Ask for a JSON object response"),
      },
      outputSchema: {
        model: z.string(),
        text: z.string(),
        usage: z.record(z.string(), z.unknown()).nullable(),
      },
      annotations: { readOnlyHint: false, openWorldHint: true },
    },
    async ({ task, context, model, max_tokens, json_output }) => {
      const c = await getCatalog(env, ctx);
      const chosen = model || c.default_model;
      await assertModelAllowed(env, chosen, ctx);
      const messages = [
        { role: "system", content: "You are a precise assistant handling a delegated sub-task. Answer directly, no preamble." },
        { role: "user", content: context ? `${task}\n\n<context>\n${context}\n</context>` : task },
      ];
      const body = sanitizeChatBody(
        env,
        { model: chosen, messages, max_tokens, ...(json_output ? { response_format: { type: "json_object" } } : {}) },
        keyHash,
      );
      const res = await callOpenRouter(env, body);
      if (!res.ok) {
        const err = await upstreamError(res);
        return { isError: true, content: [{ type: "text" as const, text: err.message }] };
      }
      const data = (await res.json()) as { model?: string; choices?: { message?: { content?: unknown } }[]; usage?: Record<string, unknown> };
      const content = data.choices?.[0]?.message?.content;
      return json({ model: data.model ?? chosen, text: typeof content === "string" ? content : JSON.stringify(content ?? ""), usage: data.usage ?? null });
    },
  );

  return server;
}

/** Stateless Streamable HTTP: a fresh server + transport per request (no sessions to hijack). */
export async function handleMcp(req: Request, env: Env, ctx: WaitUntil, keyHash: string): Promise<Response> {
  const server = buildMcpServer(env, ctx, keyHash);
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined,
    enableJsonResponse: true,
  });
  await server.connect(transport);
  return transport.handleRequest(req);
}
