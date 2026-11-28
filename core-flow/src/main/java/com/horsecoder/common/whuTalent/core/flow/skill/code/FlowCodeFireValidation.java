package com.horsecoder.common.whuTalent.core.flow.skill.code;

import cc.eamon.open.flow.core.FlowEngine;
import com.alibaba.fastjson.JSONObject;
import cc.eamon.open.flow.core.stereotype.Flow;
import cc.eamon.open.flow.spring.FlowComponent;

import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.TimeUnit;

@FlowComponent
public class FlowCodeFireValidation {

    @Flow("FLOW_CODE_PLE_FIRE_INIT")
    public void init(String taskDir, String instruction, String expectedSchema) {
        JSONObject spec = expectedSchema.trim().startsWith("{")
                ? JSONObject.parseObject(expectedSchema) : new JSONObject();
        spec.putIfAbsent("format", expectedSchema.trim().startsWith("{") ? "docx" : expectedSchema);
        spec.putIfAbsent("checklist_mode", "auto");
        spec.putIfAbsent("artifact_filename", "E119_Validation_Memo.docx");
        new FlowCodePleRouting().startEntityReview(taskDir, instruction, spec.toJSONString());
    }

    @Flow("FLOW_CODE_PLE_FIRE_FINISH")
    public void finish(String result) throws IOException {
        JSONObject board = JSONObject.parseObject(result);
        if (board.getString("artifact_path") == null || board.getString("artifact_path").isEmpty()) {
            board.put("schema_ok", false);
        }
        String saved = board.toJSONString();
        PleSkillTrace.finish(saved);
        FlowEngine.instance().register("result", saved);
    }

    @Flow("FLOW_CODE_PLE_FIRE_PREPARE")
    public void prepare(String blackboard) throws IOException, InterruptedException {
        runScript("prepare", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_FIRE_ACCEPTANCE_INPUT")
    public void acceptanceInput(String blackboard) throws IOException, InterruptedException {
        runScript("acceptance_input", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_FIRE_CONTENT_CHECK")
    public void contentCheck(String blackboard) throws IOException, InterruptedException {
        runScript("content_check", blackboard, "blackboard");
    }

    @Flow("FLOW_CODE_PLE_FIRE_REPAIR_EVIDENCE")
    public void repairEvidence(String blackboard) throws IOException, InterruptedException {
        runScript("repair_evidence", blackboard, "blackboard");
    }

    private void runScript(String action, String blackboard, String outputKey) throws IOException, InterruptedException {
        String name = "fire_" + action;
        String result = PleSkillTrace.run(name, blackboard, input -> execute(action, input));
        FlowEngine.instance().register(outputKey, result);
    }

    private String execute(String action, String blackboard) throws IOException, InterruptedException {
        Path work = Files.createTempDirectory("ple-skill-");
        Path script = work.resolve("fire_validation.py");
        Path guard = work.resolve("roundtrip_schema_guard.py");
        Path common = work.resolve("skill_common.py");
        Path input = work.resolve("input.json");
        Path output = work.resolve("output.json");
        Process process = null;
        try {
            copyResource("fire_validation.py", script);
            copyResource("roundtrip_schema_guard.py", guard);
            copyResource("skill_common.py", common);
            Files.write(input, blackboard.getBytes(StandardCharsets.UTF_8));
            String python = System.getProperty("ple.python", "python");
            long timeout = Long.getLong("ple.skill.timeout.seconds", 180L);
            process = new ProcessBuilder(python, "-B", "-E", "-s", script.toString(), action)
                    .redirectInput(input.toFile())
                    .redirectOutput(output.toFile())
                    .redirectError(ProcessBuilder.Redirect.INHERIT)
                    .start();

            if (!process.waitFor(timeout, TimeUnit.SECONDS)) {
                throw new IOException("fire_" + action + " 执行超时");
            }
            if (process.exitValue() != 0) {
                throw new IOException("fire_" + action + " 执行失败，退出码 " + process.exitValue());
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
