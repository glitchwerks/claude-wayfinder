// Shared predicate: is this tool name the model-callable dispatch tool that a
// Claude Code mod registers? Such tools surface as `mcp__<plugin>__wayfinder_dispatch`
// in transcripts and hook input. Match is by prefix/suffix so the plugin
// segment may vary; near-misses (extra suffix, bare name) do not match.

/**
 * @param {unknown} name  Tool name from a hook payload or transcript block.
 * @returns {boolean}
 */
function isDispatchToolName(name) {
  return (
    typeof name === "string" &&
    name.startsWith("mcp__") &&
    name.endsWith("__wayfinder_dispatch")
  );
}

module.exports = { isDispatchToolName };
