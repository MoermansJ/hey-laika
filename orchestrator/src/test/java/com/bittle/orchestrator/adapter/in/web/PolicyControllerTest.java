package com.bittle.orchestrator.adapter.in.web;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.bittle.orchestrator.application.port.out.OrchestratorMetricsPort;
import com.bittle.orchestrator.application.usecase.RelayGetToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostToRobotUseCase;
import com.bittle.orchestrator.application.usecase.RelayPostWithBodyToRobotUseCase;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.assertj.MockMvcTester;

@WebMvcTest(PolicyController.class)
@MockitoBean(types = {RelayGetToRobotUseCase.class, RelayPostToRobotUseCase.class,
        RelayPostWithBodyToRobotUseCase.class, OrchestratorMetricsPort.class})
class PolicyControllerTest {

    @Autowired
    private MockMvcTester mvc;

    @Autowired
    private RelayGetToRobotUseCase relayGet;

    @Autowired
    private RelayPostToRobotUseCase relayPost;

    @Autowired
    private RelayPostWithBodyToRobotUseCase relayPostWithBody;

    @Test
    void givenFramesRequested_whenGet_thenSinceAndLimitReachTheAdapterAndFramesComeBack() {
        when(relayGet.execute("bittle-1", "/policy?since=12&limit=5")).thenReturn(Map.of(
                "enabled", true, "sendsToRobot", false,
                "frames", List.of(Map.of("seq", 13, "action", List.of(0.1, -0.2)))));

        var result = mvc.get().uri("/api/robots/bittle-1/policy?since=12&limit=5").exchange();

        assertThat(result).hasStatusOk().bodyJson().isLenientlyEqualTo("""
                {"enabled": true, "sendsToRobot": false, "frames": [{"seq": 13, "action": [0.1, -0.2]}]}
                """);
    }

    @Test
    void givenNoParameters_whenGet_thenDefaultsApplyAndOutOfRangeValuesAreClamped() {
        when(relayGet.execute(any(), any())).thenReturn(Map.of());

        mvc.get().uri("/api/robots/bittle-1/policy").exchange();
        mvc.get().uri("/api/robots/bittle-1/policy?since=-4&limit=100000").exchange();

        verify(relayGet).execute("bittle-1", "/policy?since=0&limit=50");
        verify(relayGet).execute("bittle-1", "/policy?since=0&limit=300");
    }

    @Test
    void givenNonNumericSince_whenGet_thenItIsRejectedBeforeReachingTheAdapter() {
        var result = mvc.get().uri("/api/robots/bittle-1/policy?since=abc/../servo").exchange();

        assertThat(result).hasStatus4xxClientError();
        verifyNoInteractions(relayGet);
    }

    @Test
    void givenToggleAndSourcePosted_whenRelayed_thenBodyReachesTheAdapterUnchanged() {
        when(relayPostWithBody.execute(eq("bittle-1"), eq("/policy"), any()))
                .thenReturn(Map.of("enabled", true, "source", "manual"));

        var result = mvc.post().uri("/api/robots/bittle-1/policy")
                .contentType(MediaType.APPLICATION_JSON)
                .content("{\"enabled\":true,\"source\":\"manual\",\"manual\":{\"pitchDeg\":4.5}}")
                .exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.source").isEqualTo("manual");
        verify(relayPostWithBody).execute("bittle-1", "/policy",
                Map.of("enabled", true, "source", "manual", "manual", Map.of("pitchDeg", 4.5)));
    }

    @Test
    void givenReset_whenPosted_thenItIsRelayedToTheAdapter() {
        when(relayPost.execute("bittle-1", "/policy/reset")).thenReturn(Map.of("lastSeq", 0));

        var result = mvc.post().uri("/api/robots/bittle-1/policy/reset").exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.lastSeq").isEqualTo(0);
    }

    @Test
    void givenDriveToggled_whenPosted_thenTheBodyIsRelayedToTheAdapterDriveEndpoint() {
        when(relayPostWithBody.execute(eq("bittle-1"), eq("/policy/drive"), any()))
                .thenReturn(Map.of("active", true, "phase", "starting"));

        var result = mvc.post().uri("/api/robots/bittle-1/policy/drive")
                .contentType(MediaType.APPLICATION_JSON)
                .content("{\"enabled\":true,\"maxDurationS\":30}")
                .exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.phase").isEqualTo("starting");
        verify(relayPostWithBody).execute("bittle-1", "/policy/drive", Map.of("enabled", true, "maxDurationS", 30));
    }

    @Test
    void givenModelsRequested_whenGet_thenTheAdapterCatalogueComesBack() {
        when(relayGet.execute("bittle-1", "/policy/models")).thenReturn(Map.of(
                "active", "walk17", "models", List.of(Map.of("id", "walk16"), Map.of("id", "walk17"))));

        var result = mvc.get().uri("/api/robots/bittle-1/policy/models").exchange();

        assertThat(result).hasStatusOk().bodyJson().isLenientlyEqualTo("""
                {"active": "walk17", "models": [{"id": "walk16"}, {"id": "walk17"}]}
                """);
    }

    @Test
    void givenModelPicked_whenPosted_thenTheBodyIsRelayedToTheAdapter() {
        when(relayPostWithBody.execute(eq("bittle-1"), eq("/policy/model"), any()))
                .thenReturn(Map.of("active", "walk16", "models", List.of()));

        var result = mvc.post().uri("/api/robots/bittle-1/policy/model")
                .contentType(MediaType.APPLICATION_JSON)
                .content("{\"id\":\"walk16\"}")
                .exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.active").isEqualTo("walk16");
        verify(relayPostWithBody).execute("bittle-1", "/policy/model", Map.of("id", "walk16"));
    }

    @Test
    void givenKneeCheckRequested_whenPosted_thenItIsRelayedToTheAdapter() {
        when(relayPost.execute("bittle-1", "/policy/knee-check")).thenReturn(Map.of("phase", "knee_check"));

        var result = mvc.post().uri("/api/robots/bittle-1/policy/knee-check").exchange();

        assertThat(result).hasStatusOk().bodyJson().extractingPath("$.phase").isEqualTo("knee_check");
    }
}
