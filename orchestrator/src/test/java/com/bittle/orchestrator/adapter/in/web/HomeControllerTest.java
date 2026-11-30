package com.bittle.orchestrator.adapter.in.web;

import static org.assertj.core.api.Assertions.assertThat;

import com.bittle.orchestrator.application.port.out.OrchestratorMetricsPort;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.assertj.MockMvcTester;

@WebMvcTest(HomeController.class)
@MockitoBean(types = OrchestratorMetricsPort.class)
class HomeControllerTest {

    @Autowired
    private MockMvcTester mvc;

    @Test
    void givenRootRequested_whenGet_thenTheWalkPageIsServed() {
        var result = mvc.get().uri("/").exchange();

        assertThat(result).hasStatusOk();
        assertThat(result.getResponse().getForwardedUrl()).isEqualTo("/walk.html");
    }
}
