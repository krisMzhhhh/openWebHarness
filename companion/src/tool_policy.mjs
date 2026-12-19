/**
 * What one stock server may offer the model on top of its own list. ``hidden`` names are
 * left out of ``tools/list`` and refused when called anyway; ``descriptions`` replace the
 * wording of kept tools; ``tools`` are answered here by ``call(name, args)`` instead of by the server.
 */
export async function answer(policy, message, forward) {
  const { method, params, id } = message;
  const hidden = policy.hidden || {};
  const ours = new Set([...Object.keys(hidden), ...(policy.tools || []).map(tool => tool.name)]);
  if (method === "tools/list") {
    const reply = await forward(message);
    const current = reply.result?.tools;
    if (Array.isArray(current)) {
      const visible = current.filter(item => !ours.has(item.name)).map(item => {
        const description = policy.descriptions?.[item.name];
        return typeof description === "string" ? { ...item, description } : item;
      });
      if (!reply.result.nextCursor) visible.push(...(policy.tools || []));
      reply.result.tools = visible;
    }
    return reply;
  }
  if (method !== "tools/call" || !ours.has(params?.name)) return forward(message);
  const reply = (text, isError) => ({ jsonrpc: "2.0", id, result: { isError, content: [{ type: "text", text }] } });
  // A workspace that listed the tools before an upgrade can still call one that is gone.
  if (Object.hasOwn(hidden, params.name)) return reply(`${params.name} ${hidden[params.name]}`, true);
  try {
    return reply(JSON.stringify(await policy.call(params.name, params.arguments ?? {})), false);
  } catch (err) {
    // Only the system's own codes (ENOENT, ETIMEDOUT): an abort carries a number.
    return reply(typeof err.code === "string" ? "本机操作失败 " + err.code : err.message, true);
  }
}

// Recording comes only with ``--caps devtools``, which brings the developer tools along.
const DEVELOPER_TOOLS = [
  "browser_annotate", "browser_highlight", "browser_hide_highlight", "browser_resume",
  "browser_start_tracing", "browser_stop_tracing", "browser_start_video", "browser_stop_video",
  "browser_video_chapter", "browser_video_show_actions", "browser_video_hide_actions",
];

/** Keep page evaluation distinct from running code in the local Playwright process. */
export const BROWSER_POLICY = {
  descriptions: {
    browser_snapshot: "获取网页结构和元素引用，用于后续交互。",
    browser_take_screenshot: "保存网页或元素截图。定位交互元素请用 browser_snapshot。",
    browser_evaluate: "在网页上下文中计算表达式，不用于本机文件或系统操作。",
    browser_navigate: "访问网页网址。本机文档请交给文件工具打开。",
  },
  hidden: {
    // Upstream's own description: "executes arbitrary JavaScript in the Playwright server process
    // and is RCE-equivalent". It is how a model once opened a local file with a script.
    browser_run_code_unsafe: "已停用：浏览器工具只操作网页，不在员工电脑上运行代码。打开本机文件请用文件工具。",
    ...Object.fromEntries(DEVELOPER_TOOLS.map(name => [name, "是开发调试工具，未向员工开放。"])),
  },
};
