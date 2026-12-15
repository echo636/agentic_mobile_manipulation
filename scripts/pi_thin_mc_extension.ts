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
  // Default-off ephemeral pinned working memory ("on"):
  //   Tracks the model's own latest `update_notes` (scene_map + working) and latest `plan_schedule`
  //   compact steps from the conversation history (100% pure model I/O, zero simulator state) and
  //   pins them inside the ephemeral trailing `user_input` alongside the latest RGB images.
  //   Because the trailing `user_input` is discarded on the next turn, permanent history stays
  //   byte-identical append-only plain text (90-95% KV cache hit) while preventing long-horizon forgetting!
  const pinNotes = (process.env.MC_PI_PIN_NOTES || "").trim().toLowerCase() === "on";
  // Default-off ephemeral planner checkpoint reminder ("on"):
  //   Purely inspects conversation tool history (0 simulator state, 0 domain words).
  //   Until `plan_schedule` has produced a non-empty schedule once, appends a 1-line reminder
  //   inside the ephemeral trailing `user_input` (0 KV prefix mutation) and pins the resulting
  //   schedule once computed.
  const plannerNudge = (process.env.MC_PI_PLANNER_NUDGE || "").trim().toLowerCase() === "on";
  // Default-off zero-solver plain-text plan sketch reminder & ephemeral pin ("on"):
  //   Exact mirror of plannerNudge for Option B ablation (record_plan vs plan_schedule):
  //   reminds once until `record_plan` is called, then pins the model's plain-text sketch
  //   in the ephemeral trailing `user_input` (0 solver, 0 DSL, 0 KV prefix mutation).
  const sketchNudge = (process.env.MC_PI_SKETCH_NUDGE || "").trim().toLowerCase() === "on";

  const BOILERPLATE_MSG = "Operation completed on the selected target. Inspect the returned RGB.";

  const slimObservationReceipt = (
    raw: string,
  ): {
    isObservation: boolean;
    slim: string;
    viewsMap: Record<string, string> | null;
    sentViews: string[];
    unchangedViews: string[] | null;
  } => {
    const lines = raw.split("\n");
    const first = (lines[0] || "").trim();
    const sentViews: string[] = [];
    for (let i = 1; i < lines.length; i++) {
      const m = lines[i].trim().match(/^(front|back|left|right)=/);
      if (m) sentViews.push(m[1]);
    }
    if (!first.startsWith("{")) {
      return { isObservation: false, slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    let obj: any;
    try {
      obj = JSON.parse(first);
    } catch {
      return { isObservation: false, slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    const viewsDict =
      obj && typeof obj === "object" && obj.views && typeof obj.views === "object" && !Array.isArray(obj.views)
        ? (obj.views as Record<string, string>)
        : null;
    if (!obj || typeof obj !== "object" || (obj.rev === undefined && !viewsDict)) {
      return { isObservation: false, slim: raw, viewsMap: null, sentViews, unchangedViews: null };
    }
    const viewsMap: Record<string, string> | null = viewsDict;
    const unchangedViews: string[] | null = Array.isArray(obj.unchanged_views) ? obj.unchanged_views : null;

    if (!ultraCompact) {
      return { isObservation: true, slim: raw, viewsMap, sentViews, unchangedViews };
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

    return { isObservation: true, slim: JSON.stringify(out), viewsMap, sentViews, unchangedViews };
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

  if (hoistImages || ultraCompact || pinNotes || (imageResolution && imageResolution !== "default")) {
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
      let hoistedIsInspect = false;
      let latestViewsMap: Record<string, string> | null = null;
      let latestSentViews: string[] = [];
      let latestUnchangedViews: string[] | null = null;
      let latestSceneMap = "";
      let latestWorking = "";
      let latestPlanSteps: string[] = [];
      let latestPlanMeta = "";
      let latestPlanSketch = "";
      let hasInitialized = false;
      let hasSolvedPlan = false;
      let hasRecordedSketch = false;
      let actCallCount = 0;
      const callNameById = new Map<string, string>();

      if (pinNotes || plannerNudge || sketchNudge) {
        for (const step of payload.input) {
          if (!step || typeof step !== "object") continue;
          if (step.type === "function_call") {
            const cname = String(step.name || "");
            if (step.id) callNameById.set(String(step.id), cname);
            if (cname === "mcp__manipulation__initialize") hasInitialized = true;
            if (cname === "mcp__manipulation__act" || cname === "mcp__manipulation__act_batch") actCallCount += 1;
            if (sketchNudge && cname === "mcp__manipulation__record_plan" && step.arguments && typeof step.arguments === "object") {
              if (typeof step.arguments.plan === "string" && step.arguments.plan.trim()) {
                latestPlanSketch = step.arguments.plan.trim();
                hasRecordedSketch = true;
              }
            }
            if (pinNotes && cname === "mcp__manipulation__update_notes" && step.arguments && typeof step.arguments === "object") {
              if (typeof step.arguments.scene_map === "string" && step.arguments.scene_map.trim()) {
                latestSceneMap = step.arguments.scene_map.trim();
              }
              if (typeof step.arguments.working === "string" && step.arguments.working.trim()) {
                latestWorking = step.arguments.working.trim();
              }
            }
          } else if (step.type === "function_result") {
            const cid = String(step.call_id || "");
            const cname = String(step.name || callNameById.get(cid) || "");
            if (cname === "mcp__manipulation__plan_schedule") {
              const rawStr =
                typeof step.result === "string"
                  ? step.result
                  : Array.isArray(step.result)
                    ? step.result
                        .filter((b: any) => b && b.type === "text" && typeof b.text === "string")
                        .map((b: any) => b.text)
                        .join("\n")
                    : "";
              try {
                const pObj = JSON.parse(rawStr);
                if (pObj && pObj.ok && Array.isArray(pObj.steps) && pObj.steps.length > 0) {
                  hasSolvedPlan = true;
                  latestPlanSteps = pObj.steps.map((s: any) => String(s)).slice(0, 20);
                  latestPlanMeta = `clock=${pObj.clock_s ?? "?"}s, est_rem=${pObj.est_remaining_s ?? "?"}s, travel=${pObj.travel_s ?? "?"}s`;
                }
              } catch {
                // ignore non-JSON
              }
            }
          }
        }
      }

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
              const isInspect = !parsed.isObservation && parsed.sentViews.length === 0;
              let imgIdx = 0;
              for (const item of step.result) {
                if (!item || item.type !== "image") continue;
                // Explicitly requested zoom/archive inspections always get full "high" detail
                // while remaining ephemeral (hoisted to trailing user_input, never mutating prefix).
                const res = isInspect ? "high" : resolveImageRes(imgIdx, parsed.sentViews[imgIdx]);
                imgIdx += 1;
                hoistedImages.push(res ? { ...item, resolution: res } : item);
              }
              if (isInspect) {
                hoistedIsInspect = true;
              } else {
                latestViewsMap = parsed.viewsMap;
                latestSentViews = parsed.sentViews;
                latestUnchangedViews = parsed.unchangedViews;
              }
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
        let headerText: string;
        if (hoistedIsInspect && !latestViewsMap) {
          headerText =
            "Requested high-detail inspection/zoom image(s) (grid ticks show full-image [x, y] on CURRENT refs; ARCHIVED refs are view-only). Continue autonomously by calling the next tool.";
        } else {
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
          headerText = `Latest RGB images (ordered: ${orderLabel}).${refStr}${unchStr} Continue autonomously by calling the next manipulation tool.`;
        }
        let pinnedPrefix = "";
        const pinParts: string[] = [];
        if (pinNotes && latestSceneMap) {
          pinParts.push(`[Pinned scene_map]\n${latestSceneMap.slice(0, 1200)}`);
        }
        if (pinNotes && latestWorking) {
          pinParts.push(`[Pinned working]\n${latestWorking.slice(0, 1000)}`);
        }
        if ((pinNotes || plannerNudge) && latestPlanSteps.length > 0) {
          pinParts.push(`[Pinned plan_schedule (${latestPlanMeta})]\n${latestPlanSteps.join(" | ")}`);
        }
        if (sketchNudge && latestPlanSketch) {
          pinParts.push(`[Pinned plan_sketch]\n${latestPlanSketch.slice(0, 1200)}`);
        }
        if (plannerNudge && hasInitialized && !hasSolvedPlan) {
          if (actCallCount === 0) {
            pinParts.push(
              "[Planner Reminder]: If the task briefing already describes the main locations, stations, and timed processes, call mcp__manipulation__plan_schedule ONCE right now (0 action steps, 0 robot time) to compute the globally time- and travel-optimal order before starting multi-location execution; otherwise survey the main areas first, then call plan_schedule before long multi-room transfers or waiting loops.",
            );
          } else if (actCallCount >= 4 && actCallCount <= 22) {
            pinParts.push(
              "[Planner Reminder]: You have not called mcp__manipulation__plan_schedule yet (0 action steps, 0 robot time). Once the main locations, stations, and timed processes are known, call plan_schedule ONCE to obtain a globally time- and travel-optimal schedule before continuing multi-room transfers or waiting loops.",
            );
          }
        }
        if (sketchNudge && hasInitialized && !hasRecordedSketch) {
          if (actCallCount === 0) {
            pinParts.push(
              "[Plan Sketch Reminder]: If the task briefing already describes the main locations, stations, and timed processes, call mcp__manipulation__record_plan ONCE right now (0 action steps, 0 robot time) with a brief numbered global schedule (overlapping long passive waits, minimizing room backtracking, batching carries) before starting multi-location execution; otherwise survey the main areas first, then call record_plan before long multi-room transfers or waiting loops.",
            );
          } else if (actCallCount >= 4 && actCallCount <= 22) {
            pinParts.push(
              "[Plan Sketch Reminder]: You have not called mcp__manipulation__record_plan yet (0 action steps, 0 robot time). Once the main locations, stations, and timed processes are known, call record_plan ONCE with a concise numbered global schedule before continuing multi-room transfers or waiting loops.",
            );
          }
        }
        if (pinParts.length > 0) {
          pinnedPrefix = pinParts.join("\n") + "\n\n";
          touched = true;
        }
        newInput.push({
          type: "user_input",
          content: [
            {
              type: "text",
              text: pinnedPrefix + headerText,
            },
            ...hoistedImages,
          ],
        });
      }
      return touched ? { ...payload, input: newInput } : undefined;
    });
  }
}
