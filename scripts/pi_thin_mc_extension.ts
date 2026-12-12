import fs from "node:fs";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function parseJsonEnv<T>(name: string, fallback: T): T {
  const raw = process.env[name];
  if (!raw) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

export default function (pi: ExtensionAPI) {
  const mcpCommand = process.env.MC_PI_MCP_CMD;
  const mcpArgs = parseJsonEnv<string[]>("MC_PI_MCP_ARGS_JSON", []);
  const mcpPythonPath = process.env.MC_PI_PYTHONPATH || "";
  const keepLatest = Math.max(0, Number.parseInt(process.env.MC_PI_KEEP_LATEST_IMAGES || "1", 10) || 1);
  const statsFile = process.env.MC_PI_PRUNE_STATS_FILE || "";
  // Default-off image resolution control for Gemini Interactions API:
  //   "" | "default" -> untouched (Gemini default high = ~1100 tok/img)
  //   "low"          -> all images "low" (~266 tok/img = 4x fewer vision tokens)
  //   "medium"       -> all images "medium" (~539 tok/img = 2x fewer vision tokens)
  //   "adaptive"     -> front view (index 0) "medium" (539 tok), side/back views "low" (266 tok) = ~1352 tok/turn
  //   "adaptive_high"-> front view (index 0) "high" (1100 tok), side/back views "low" (266 tok) = ~1912 tok/turn
  const imageResolution = (process.env.MC_PI_IMAGE_RESOLUTION || "").trim().toLowerCase();
  // Default-off append-only KV-cache optimization ("on"):
  //   Hoists the latest kept toolResult images out of `function_result` into a single trailing `user_input`
  //   step at request time. This solves TWO Gemini Interactions API pitfalls at once:
  //     1. Every `function_result` becomes pure text from its very first turn, so pruning old images on turn t+1
  //        NEVER mutates any historical prefix -> preserves high sliding KV cache hit rate!
  //     2. Mixing image resolutions (front=medium/high + side/back=low) works inside `user_input` (1352/1912 tok)
  //        whereas Gemini silently reverts mixed resolutions inside `function_result` back to all-high (4495 tok).
  const hoistImages = (process.env.MC_PI_HOIST_IMAGES || "").trim().toLowerCase() === "on";
  // Default-off ultra-compact permanent receipt history ("on"):
  //   Deterministically slims every observation function_result to ~15 tokens (~45 chars) while placing
  //   current view image_ref mappings strictly in the ephemeral trailing user_input alongside the hoisted
  //   images. Preserves 100% byte-identical append-only KV prefix across turns and keeps all errors/batch/
  //   material-transfer/finish_guard fields untouched.
  const ultraCompact = (process.env.MC_PI_ULTRA_COMPACT || "").trim().toLowerCase() === "on";

  const BOILERPLATE_MSG = "Operation completed on the selected target. Inspect the returned RGB.";

  const slimObservationReceipt = (
    raw: string,
  ): { slim: string; viewsMap: Record<string, string> | null; sentViews: string[]; unchangedViews: string[] | null } => {
    const lines = raw.split("\n");
    const first = (lines[0] || "").trim();
    const sentViews: string[] = [];
    for (let i = 1; i < lines.length; i++) {
      const m = lines[i].trim().match(/^(front|back|left|right)=/);
      if (m) sentViews.push(m[1]);
    }
    if (!first.startsWith("{")) {
      return { slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    let obj: any;
    try {
      obj = JSON.parse(first);
    } catch {
      return { slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    if (!obj || typeof obj !== "object" || (obj.rev === undefined && !obj.views)) {
      return { slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    const viewsMap: Record<string, string> | null =
      obj.views && typeof obj.views === "object" ? obj.views : null;
    const unchangedViews: string[] | null = Array.isArray(obj.unchanged_views) ? obj.unchanged_views : null;

    if (!ultraCompact) {
      return { slim: raw, viewsMap, sentViews, unchangedViews };
    }

    const out: Record<string, any> = {};
    if ("ok" in obj) out.ok = obj.ok;
    if ("rev" in obj) out.rev = obj.rev;
    if (obj.clock && typeof obj.clock.total_s === "number") out.t = obj.clock.total_s;
    if (typeof obj.steps_left === "number") out.left = obj.steps_left;

    if (obj.effect && typeof obj.effect === "object") {
      const eff: Record<string, any> = {};
      for (const [k, v] of Object.entries(obj.effect)) {
        if (k === "primitive") continue; // already visible in the function_call right above
        if (k === "local_adjustment" && v && typeof v === "object") {
          const la: any = v;
          if (la.operation_committed === true && (!la.message || la.message === BOILERPLATE_MSG)) {
            continue;
          }
          eff[k] = v;
          continue;
        }
        if (k === "message" && v === BOILERPLATE_MSG) continue;
        eff[k] = v;
      }
      if (Object.keys(eff).length > 0) out.eff = eff;
    }

    for (const keepKey of [
      "initialized",
      "closed",
      "outcome",
      "reason",
      "error",
      "batch",
      "budget_msg",
      "rolling_handoff",
      "failure_memory",
      "finish_guard",
      "state_memory",
      "auxiliary_feedback",
    ]) {
      if (keepKey in obj && obj[keepKey] !== undefined) {
        out[keepKey] = obj[keepKey];
      }
    }

    return { slim: JSON.stringify(out), viewsMap, sentViews, unchangedViews };
  };

  if (mcpCommand) {
    pi.registerMcpServer("manipulation", {
      command: mcpCommand,
      args: mcpArgs,
      env: {
        ...(mcpPythonPath ? { PYTHONPATH: mcpPythonPath } : {}),
        PYTHONDONTWRITEBYTECODE: "1",
      },
      exposure: "direct",
      timeout: 3600,
    });
  }

  let turnIdx = 0;

  pi.on("context", async (event) => {
    turnIdx += 1;
    const messages = event.messages;
    const imageMsgIndices: number[] = [];

    for (let i = 0; i < messages.length; i++) {
      const m: any = messages[i];
      if (m && m.role === "toolResult" && Array.isArray(m.content)) {
        if (m.content.some((b: any) => b && b.type === "image")) {
          imageMsgIndices.push(i);
        }
      }
    }

    const totalImageMsgs = imageMsgIndices.length;
    if (keepLatest === 0 || totalImageMsgs <= keepLatest) {
      if (statsFile) {
        try {
          fs.appendFileSync(
            statsFile,
            JSON.stringify({
              ts: Date.now() / 1000,
              turn: turnIdx,
              image_tool_results: totalImageMsgs,
              kept_tool_results: totalImageMsgs,
              dropped_images: 0,
              image_resolution: imageResolution || "default",
            }) + "\n",
          );
        } catch {
          // ignore telemetry write errors
        }
      }
      return undefined;
    }

    const keepSet = new Set(imageMsgIndices.slice(-keepLatest));
    let droppedImages = 0;
    let keptImages = 0;

    const pruned = messages.map((m: any, idx: number) => {
      if (!m || m.role !== "toolResult" || !Array.isArray(m.content)) {
        return m;
      }
      if (keepSet.has(idx)) {
        keptImages += m.content.filter((b: any) => b && b.type === "image").length;
        return m;
      }
      const hasImg = m.content.some((b: any) => b && b.type === "image");
      if (!hasImg) return m;

      const textBlocks = m.content.filter((b: any) => b && b.type !== "image");
      droppedImages += m.content.length - textBlocks.length;
      if (textBlocks.length === 0) {
        textBlocks.push({ type: "text", text: "[prior images pruned]" });
      }
      return { ...m, content: textBlocks };
    });

    if (statsFile) {
      try {
        fs.appendFileSync(
          statsFile,
          JSON.stringify({
            ts: Date.now() / 1000,
            turn: turnIdx,
            image_tool_results: totalImageMsgs,
            kept_tool_results: keepLatest,
            kept_images: keptImages,
            dropped_images: droppedImages,
            image_resolution: imageResolution || "default",
          }) + "\n",
        );
      } catch {
        // ignore telemetry write errors
      }
    }

    return { messages: pruned };
  });

  if (hoistImages || ultraCompact || (imageResolution && imageResolution !== "default")) {
    const resolveImageRes = (imgIdx: number, viewName?: string): string | undefined => {
      if (!imageResolution || imageResolution === "default") return undefined;
      const isFront = viewName ? viewName === "front" : imgIdx === 0;
      if (imageResolution === "adaptive") return isFront ? "medium" : "low";
      if (imageResolution === "adaptive_high") return isFront ? "high" : "low";
      return imageResolution;
    };

    pi.on("before_provider_request", (event: any) => {
      const payload = event?.payload;
      if (!payload || !Array.isArray(payload.input)) {
        return undefined;
      }
      let touched = false;
      const hoistedImages: any[] = [];
      let latestViewsMap: Record<string, string> | null = null;
      let latestSentViews: string[] = [];
      let latestUnchangedViews: string[] | null = null;

      const patchList = (items: any[], sentViews: string[] = []) => {
        let imgIdx = 0;
        return items.map((item: any) => {
          if (!item || item.type !== "image") return item;
          const res = resolveImageRes(imgIdx, sentViews[imgIdx]);
          imgIdx += 1;
          if (!res) return item;
          touched = true;
          return { ...item, resolution: res };
        });
      };

      const newInput = payload.input.map((step: any) => {
        if (!step || typeof step !== "object") return step;
        if (step.type === "function_result") {
          if (typeof step.result === "string") {
            if (ultraCompact) {
              const parsed = slimObservationReceipt(step.result);
              if (parsed.slim !== step.result) {
                touched = true;
                return { ...step, result: parsed.slim };
              }
            }
            return step;
          }
          if (Array.isArray(step.result)) {
            const rawText = step.result
              .filter((item: any) => item && item.type === "text" && typeof item.text === "string")
              .map((item: any) => item.text)
              .join("\n");
            const parsed = slimObservationReceipt(rawText);
            if (hoistImages && step.result.some((item: any) => item && item.type === "image")) {
              let imgIdx = 0;
              for (const item of step.result) {
                if (!item || item.type !== "image") continue;
                const res = resolveImageRes(imgIdx, parsed.sentViews[imgIdx]);
                imgIdx += 1;
                hoistedImages.push(res ? { ...item, resolution: res } : item);
              }
              latestViewsMap = parsed.viewsMap;
              latestSentViews = parsed.sentViews;
              latestUnchangedViews = parsed.unchangedViews;
              touched = true;
              // Byte-identical string to what future turns emit -> 100% immutable append-only KV prefix!
              return { ...step, result: parsed.slim };
            }
            return { ...step, result: patchList(step.result, parsed.sentViews) };
          }
        }
        if (step.type === "user_input" && Array.isArray(step.content)) {
          return { ...step, content: patchList(step.content) };
        }
        return step;
      });

      if (hoistedImages.length > 0) {
        const orderLabel = latestSentViews.length > 0 ? latestSentViews.join(", ") : "front, back, left, right";
        const refParts: string[] = [];
        if (latestViewsMap) {
          for (const v of ["front", "back", "left", "right"]) {
            if (latestViewsMap[v]) refParts.push(`${v}=${latestViewsMap[v]}`);
          }
        }
        const refStr = refParts.length > 0 ? ` Current image_refs: ${refParts.join(", ")}.` : "";
        const unchStr =
          latestUnchangedViews && latestUnchangedViews.length > 0
            ? ` Unchanged views omitted (same scene as previous stance, image_refs still valid): ${latestUnchangedViews.join(", ")}.`
            : "";
        newInput.push({
          type: "user_input",
          content: [
            {
              type: "text",
              text: `Latest RGB images (ordered: ${orderLabel}).${refStr}${unchStr} Continue autonomously by calling the next manipulation tool.`,
            },
            ...hoistedImages,
          ],
        });
      }
      return touched ? { ...payload, input: newInput } : undefined;
    });
  }
}
