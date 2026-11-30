package com.bittle.orchestrator.adapter.in.web;

import com.bittle.orchestrator.application.usecase.RelayGetToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostWithBodyToRobotUseCase;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import java.util.Map;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@RestController
@Tag(name = "Walking policy", description = "A trained walking policy. Observed: what goes into it and what "
        + "would come out, nothing sent to the robot. Driving (`/drive`): the adapter submits its 10 Hz leg "
        + "targets through the arbiter, so Laika walks.")
@RequestMapping("/api/robots/{robotId}/policy")
public class PolicyController {

    private final RelayGetToRobotUseCase relayGet;
    private final RelayPostToRobotUseCase relayPost;
    private final RelayPostWithBodyToRobotUseCase relayPostWithBody;

    public PolicyController(RelayGetToRobotUseCase relayGet, RelayPostToRobotUseCase relayPost,
                            RelayPostWithBodyToRobotUseCase relayPostWithBody) {
        this.relayGet = relayGet;
        this.relayPost = relayPost;
        this.relayPostWithBody = relayPostWithBody;
    }

    @Operation(summary = "Policy status and its newest frames",
            description = "Each frame holds the sensor read, the 32 observation numbers by name, the 8 "
                    + "actions the policy produced and the leg targets (degrees, the simulation's "
                    + "mirrored leg frame) they mean. Frames newer than `since` only. Relayed to the adapter.")
    @GetMapping
    public Map<String, Object> status(@PathVariable String robotId,
                                      @RequestParam(defaultValue = "0") long since,
                                      @RequestParam(defaultValue = "50") int limit) {
        return relayGet.execute(robotId, "/policy?since=" + Math.max(0, since)
                + "&limit=" + Math.max(1, Math.min(limit, 300)));
    }

    @Operation(summary = "Switch the policy on or off, pick its input",
            description = "Body, any subset: {enabled: bool, source: live|manual, "
                    + "manual: {rollDeg, pitchDeg, yawDeg}}. `live` reads Laika's tilt "
                    + "sensor (read-only); `manual` uses the given angles. The output is recorded and "
                    + "never sent to the robot (that is `/drive`). 409 while the policy is driving. "
                    + "Relayed to the adapter.")
    @PostMapping
    public Map<String, Object> configure(@PathVariable String robotId,
                                         @RequestBody Map<String, Object> body) {
        return relayPostWithBody.execute(robotId, "/policy", body);
    }

    @Operation(summary = "Let the policy walk Laika, or stop it",
            description = "Body: {enabled: bool, maxDurationS?: number (1..600)}. Enabling stands her up, "
                    + "switches the firmware's gyro balancing off and sends the policy's leg targets through "
                    + "the arbiter (manual priority); disabling, the time limit, a tip-over or a lost tilt "
                    + "sensor stand her up (lie her down after a fall) and switch balancing back on. "
                    + "409 `refused` with a message when it will not start: low battery, battery unreadable, "
                    + "autonomous loop running, a reversed knee check, no exported policy. Relayed to the adapter.")
    @PostMapping("/drive")
    public Map<String, Object> drive(@PathVariable String robotId,
                                     @RequestBody Map<String, Object> body) {
        return relayPostWithBody.execute(robotId, "/policy/drive", body);
    }

    @Operation(summary = "Check which way a positive knee angle moves her lower leg",
            description = "Stands her up, raises both front knees 15 degrees, reads the body pitch and puts "
                    + "them back. The simulation predicts about -3 degrees (nose up). The verdict "
                    + "(`as simulated`, `reversed`, `inconclusive`) shows in `drive.kneeCheck` of the policy "
                    + "status; `reversed` blocks the walk. Run it on the floor, not in the harness. "
                    + "409 while the policy is walking. Relayed to the adapter.")
    @PostMapping("/knee-check")
    public Map<String, Object> kneeCheck(@PathVariable String robotId) {
        return relayPost.execute(robotId, "/policy/knee-check");
    }

    @Operation(summary = "The installed walking policies",
            description = "Every exported policy folder the adapter holds (one per training run) and which "
                    + "one is loaded: `{active, models: [{id, dir, label, maxTargetStepDeg, controlHz}]}`. "
                    + "Relayed to the adapter.")
    @GetMapping("/models")
    public Map<String, Object> models(@PathVariable String robotId) {
        return relayGet.execute(robotId, "/policy/models");
    }

    @Operation(summary = "Load another installed walking policy",
            description = "Body: `{id: <run name from /models>}`. 404 for an unknown run, 409 while the "
                    + "policy is walking. Returns the same payload as `/models`. Relayed to the adapter.")
    @PostMapping("/model")
    public Map<String, Object> selectModel(@PathVariable String robotId,
                                           @RequestBody Map<String, Object> body) {
        return relayPostWithBody.execute(robotId, "/policy/model", body);
    }

    @Operation(summary = "Start a fresh episode",
            description = "Clears the action history, the rhythm clock, the heading goal and the frame log. "
                    + "Relayed to the adapter.")
    @PostMapping("/reset")
    public Map<String, Object> reset(@PathVariable String robotId) {
        return relayPost.execute(robotId, "/policy/reset");
    }
}
