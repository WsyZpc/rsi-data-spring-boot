package com.horsecoder.common.whuTalent.core.flow.skill.code;

import cc.eamon.open.flow.core.FlowEngine;
import cc.eamon.open.flow.core.stereotype.Flow;
import cc.eamon.open.flow.spring.FlowComponent;

import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.TimeUnit;

@FlowComponent
public class FlowCodeEstimateReview {

    @Flow("FLOW_CODE_PLE_ESTIMATE_PREPARE")
    public void prepare(String blackboard) throws IOException, InterruptedException {
        runScript("prepare", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_INVENTORY")
    public void inventory(String blackboard) throws IOException, InterruptedException {
        runScript("inventory", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_BIND_EVIDENCE")
    public void bindEvidence(String blackboard) throws IOException, InterruptedException {
        runScript("bind_evidence", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_MAPPING")
    public void mapping(String blackboard) throws IOException, InterruptedException {
        runScript("mapping", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_EXPORT")
    public void export(String blackboard) throws IOException, InterruptedException {
        runScript("export", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_VERIFY")
    public void verify(String blackboard) throws IOException, InterruptedException {
        runScript("verify", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_ENTRY")
    public void entry(String blackboard) {
        com.alibaba.fastjson.JSONObject board = com.alibaba.fastjson.JSONObject.parseObject(blackboard);
        String entry = (String) board.remove("estimate_resume_node");
        if (entry == null) entry = "CHECKLIST";
        if (!java.util.Arrays.asList("CHECKLIST", "INVENTORY", "MAP").contains(entry))
            throw new IllegalArgumentException("Invalid estimate resume node: " + entry);
        FlowEngine.instance().register("entry", entry).register("blackboard", board.toJSONString());
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_ROUTE")
    public void route(String blackboard) throws IOException, InterruptedException {
        String result = PleSkillTrace.run("estimate_route", blackboard, input -> execute("route", input));
        String status = com.alibaba.fastjson.JSONObject.parseObject(result).getString("route_status");
        FlowEngine.instance().register("route_status", status).register("blackboard", result);
    }

    @Flow("FLOW_CODE_PLE_ESTIMATE_FINISH")
    public void finish(String blackboard) throws IOException {
        com.alibaba.fastjson.JSONObject board = com.alibaba.fastjson.JSONObject.parseObject(blackboard);
        if ("TRANSPORT_PAUSED".equals(board.getString("route_status"))) board.put("schema_ok", false);
        if (!board.getBooleanValue("schema_ok") && !"TRANSPORT_PAUSED".equals(board.getString("route_status"))) {
            board.put("route_status", "EVIDENCE_HOLD");
        }
        String result = board.toJSONString();
        PleSkillTrace.finish(result);
        FlowEngine.instance().register("result", result);
    }

    private void runScript(String action, String blackboard, String outputKey) throws IOException, InterruptedException {
        String name = "estimate_" + action;
        String result = PleSkillTrace.run(name, blackboard, input -> execute(action, input));
        FlowEngine.instance().register(outputKey, result);
    }

    private String execute(String action, String blackboard) throws IOException, InterruptedException {
        Path work = Files.createTempDirectory("ple-skill-");
        Path script = work.resolve("estimate_review.py");
        Path guard = work.resolve("roundtrip_schema_guard.py");
        Path common = work.resolve("skill_common.py");
        Path table = work.resolve("table_reconciliation.py");
        Path input = work.resolve("input.json");
        Path output = work.resolve("output.json");
        Process process = null;
        try {
            copyResource("estimate_review.py", script);
            copyResource("roundtrip_schema_guard.py", guard);
            copyResource("skill_common.py", common);
            if ("mapping".equals(action)) {
                copyResource("table_reconciliation.py", table);
            }
            Files.write(input, blackboard.getBytes(StandardCharsets.UTF_8));
            String python = System.getProperty("ple.python", "python");
            long timeout = Long.getLong("ple.skill.timeout.seconds", 180L);
            process = new ProcessBuilder(python, "-B", "-E", "-s", script.toString(), action)
                    .redirectInput(input.toFile())
                    .redirectOutput(output.toFile())
                    .redirectError(ProcessBuilder.Redirect.INHERIT)
                    .start();

            if (!process.waitFor(timeout, TimeUnit.SECONDS)) {
                throw new IOException("estimate_" + action + " 执行超时");
            }
            if (process.exitValue() != 0) {
                throw new IOException("estimate_" + action + " 执行失败，退出码 " + process.exitValue());
            }

            return new String(Files.readAllBytes(output), StandardCharsets.UTF_8);
        } finally {
            if (process != null && process.isAlive()) {
                process.destroyForcibly();
                process.waitFor(2, TimeUnit.SECONDS);
            }
            Files.deleteIfExists(input);
            Files.deleteIfExists(output);
            Files.deleteIfExists(guard);
            Files.deleteIfExists(script);
            Files.deleteIfExists(common);
            Files.deleteIfExists(table);
            Files.deleteIfExists(work);
        }
    }

    private void copyResource(String name, Path target) throws IOException {
        try (InputStream source = getClass().getResourceAsStream("/skills/" + name)) {
            if (source == null) {
                throw new IOException("找不到 Python 资源 /skills/" + name);
            }
            Files.copy(source, target);
        }
    }
}
