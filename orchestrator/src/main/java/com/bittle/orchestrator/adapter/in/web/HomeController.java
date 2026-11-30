package com.bittle.orchestrator.adapter.in.web;

import io.swagger.v3.oas.annotations.Hidden;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.GetMapping;

/** The home page is the walk page; the full console stays at /index.html. */
@Controller
@Hidden
public class HomeController {

    @GetMapping("/")
    public String home() {
        return "forward:/walk.html";
    }
}
