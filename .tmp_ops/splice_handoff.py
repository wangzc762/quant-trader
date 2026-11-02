# -*- coding: utf-8 -*-
import io

with io.open(r"D:\project\quant-trader\HANDOFF.md", encoding="utf-8") as f:
    lines = f.read().split("\n")

i = lines.index("## 待续")
j = next(k for k in range(i + 1, len(lines)) if lines[k].startswith("## 常用操作"))

with io.open(r"D:\project\quant-trader\.tmp_ops\handoff_pending.md", encoding="utf-8") as f:
    new = f.read().rstrip("\n").split("\n")

out = lines[:i] + new + ["", ""] + lines[j:]
with io.open(r"D:\project\quant-trader\HANDOFF.md", "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(out))

print("replaced lines %d..%d with %d lines" % (i + 1, j, len(new)))
