package com.bittle.orchestrator.adapter.in.web;

import com.bittle.orchestrator.application.usecase.RelayGetToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostWithBodyToRobotUseCase;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import java.util.Map;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@Tag(name = "Firmware walk", description = "The firmware's own pre-programmed walk (`kwkF`), played once through "
        + "the adapter's arbiter. The counterpart of the walking policy for the walk demo page.")
@RequestMapping("/api/robots/{robotId}/firmware-walk")
public class FirmwareWalkController {

    private final RelayGetToRobotUseCase relayGet;
    private final RelayPostWithBodyToRobotUseCase relayPostWithBody;

    public FirmwareWalkController(RelayGetToRobotUseCase relayGet, RelayPostWithBodyToRobotUseCase relayPostWithBody) {
        this.relayGet = relayGet;
        this.relayPostWithBody = relayPostWithBody;
    }

    @Operation(summary = "Firmware walk status",
            description = "`{active, phase: idle|standing|walking, elapsedS, lastStop}`. Relayed to the adapter.")
    @GetMapping
    public Map<String, Object> status(@PathVariable String robotId) {
        return relayGet.execute(robotId, "/firmware-walk");
    }

    @Operation(summary = "Play the firmware walk once",
            description = "Body: `{enabled: true}`. Stands her up, sends the firmware's default walk (`kwkF`) once "
                    + "and stands her up after. It cannot be interrupted or timed: the firmware answers nothing "
                    + "until the gait is done, so `{enabled: false}` is a 409. 400 for a bad body, 409 `refused` "
                    + "while the walking policy or the adapter's own autonomous loop is moving her. "
                    + "Relayed to the adapter.")
    @PostMapping
    public Map<String, Object> toggle(@PathVariable String robotId, @RequestBody Map<String, Object> body) {
        return relayPostWithBody.execute(robotId, "/firmware-walk", body);
    }
}
