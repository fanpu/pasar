import "@fontsource/nunito/500.css";
import "@fontsource/nunito/600.css";
import "@fontsource/nunito/700.css";
import "@fontsource/nunito/800.css";
import "@fontsource/nunito/900.css";
import "./app.css";
import { mount } from "svelte";
import App from "./App.svelte";
import CpuDashboard from "./CpuDashboard.svelte";

const dashboard = /^\/cpu\/?$/.test(location.pathname) ? CpuDashboard : App;
mount(dashboard, { target: document.getElementById("app")! });
