package com.bittle.orchestrator.adapter.in.web;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.bittle.orchestrator.application.port.out.OrchestratorMetricsPort;
import com.bittle.orchestrator.application.usecase.RelayGetToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostWithBodyToRobotUseCase;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.assertj.MockMvcTester;

@WebMvcTest(FirmwareWalkController.class)
@MockitoBean(types = {RelayGetToRobotUseCase.class, RelayPostWithBodyToRobotUseCase.class,
        OrchestratorMetricsPort.class})
class FirmwareWalkControllerTest {

    @Autowired
    private MockMvcTester mvc;

    @Autowired
    private RelayGetToRobotUseCase relayGet;

    @Autowired
    private RelayPostWithBodyToRobotUseCase relayPostWithBody;

    @Test
    void givenStatusRequested_whenGet_thenTheAdapterStatusComesBack() {
        when(relayGet.execute("bittle-1", "/firmware-walk")).thenReturn(Map.of("active", true, "phase", "walking"));

        var result = mvc.get().uri("/api/robots/bittle-1/firmware-walk").exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.phase").isEqualTo("walking");
    }

    @Test
    void givenWalkStarted_whenPosted_thenTheBodyIsRelayedToTheAdapter() {
        when(relayPostWithBody.execute(eq("bittle-1"), eq("/firmware-walk"), any()))
                .thenReturn(Map.of("active", true, "phase", "standing"));

        var result = mvc.post().uri("/api/robots/bittle-1/firmware-walk")
                .contentType(MediaType.APPLICATION_JSON)
                .content("{\"enabled\":true}")
                .exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.phase").isEqualTo("standing");
        verify(relayPostWithBody).execute("bittle-1", "/firmware-walk", Map.of("enabled", true));
    }
}
