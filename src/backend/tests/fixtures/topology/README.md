# 问答基线

企业原文、原始答案和标注明细保存在受控目录。不要提交令牌、真实资产记录或个人信息。
在 src/backend 目录执行下列命令，输出目录须为测试专用目录。

```bash
../../.venv/bin/python scripts/eval_topology.py --mode offline --fixture "$FIXTURE" --output "$OUT" --repeat 3
../../.venv/bin/python scripts/eval_topology.py --mode live --fixture "$FIXTURE" --output "$OUT" --repeat 3 --project-id "$TEST_PID"
```

每行一个 JSON 对象。case_id 唯一，source_hash 为原件 SHA256，evidence_locations 为原文定位。
anchor_ids、target_ids、required_edges、forbidden_claims、rule_ids 和 scope 用于人工核查。
required_terms 是每组至少命中一个的等价写法；分词仅作初筛，不将命中当成语义通过。
离线 graph 包含 nodes (id,label,type)、edges (src,predicate,dst)。离线用真实路径引擎，不调用模型。
在线须通过 JWT 环境变量传只读测试账号的登录凭证，指定已上传对应资料的隔离项目，结果会写入问答历史。
比较同一来源、同一配置、相同用例的结果。独立审定的 reviewed.jsonl 中每行含 case_id、round、source_hash、correct、covered、cause；
cause 取 source/chunk/graph/retrieval/answer/ui/ok。有诊断信息时还需 request_id。用 --reviewed 指定，未判项不能计通过。
