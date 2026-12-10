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
  //   "" | "default" -> untouched (Gemini default high = 1120 tok/img)
  //   "low"          -> all images "low" (280 tok/img = 4x fewer vision tokens)
  //   "medium"       -> all images "medium" (560 tok/img = 2x fewer vision tokens)
  //   "adaptive"     -> front view (index 0) "medium" (560 tok), side/back views "low" (280 tok) = 1400 tok/turn
  const imageResolution = (process.env.MC_PI_IMAGE_RESOLUTION || "").trim().toLowerCase();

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

  if (imageResolution && imageResolution !== "default") {
    pi.on("before_provider_request", (event: any) => {
      const payload = event?.payload;
      if (!payload || !Array.isArray(payload.input)) {
        return undefined;
      }
      let touched = false;
      const newInput = payload.input.map((step: any) => {
        if (!step || typeof step !== "object") return step;
        const patchList = (items: any[]) => {
          let imgIdx = 0;
          return items.map((item: any) => {
            if (!item || item.type !== "image") return item;
            const res =
              imageResolution === "adaptive"
                ? imgIdx === 0
                  ? "medium"
                  : "low"
                : imageResolution;
            imgIdx += 1;
            touched = true;
            return { ...item, resolution: res };
          });
        };
        if (step.type === "function_result" && Array.isArray(step.result)) {
          return { ...step, result: patchList(step.result) };
        }
        if (step.type === "user_input" && Array.isArray(step.content)) {
          return { ...step, content: patchList(step.content) };
        }
        return step;
      });
      return touched ? { ...payload, input: newInput } : undefined;
    });
  }
}
