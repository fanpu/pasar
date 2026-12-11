<script lang="ts">
  import type { Mood } from "../lib/mood";

  interface Props {
    mood: Mood;
    image: string;
    bounceKey: number;
    onsubmit?: () => void;
    dashboard?: "gpu" | "cpu";
    gpuDashboard?: boolean;
  }
  let { mood, image, bounceKey, onsubmit, dashboard = "gpu", gpuDashboard = true }: Props = $props();
</script>

<header>
  {#key bounceKey}
    <img class="mascot" src={image} alt="" width="118" height="118" />
  {/key}
  <div class="bubble"><h1>{mood.say}</h1><small>{mood.sub}</small></div>
  <span class="brand">pasar</span>
  {#if gpuDashboard}
    <nav aria-label="Dashboards">
      <a href="/" aria-current={dashboard === "gpu" ? "page" : undefined}>GPU</a>
      <a href="/cpu" aria-current={dashboard === "cpu" ? "page" : undefined}>CPU</a>
    </nav>
  {/if}
  {#if onsubmit}<button class="submit" onclick={onsubmit}>+ submit</button>{/if}
</header>

<style>
  header { display: flex; align-items: center; gap: 14px; }
  .brand { margin-left: auto; font-weight: 900; font-size: 20px; color: var(--accent-ink); letter-spacing: .3px; }
  .mascot { width: 118px; height: 118px; flex: none; animation: bounce .6s ease; }
  @keyframes bounce {
    0% { transform: translateY(0); }
    30% { transform: translateY(-12px); }
    60% { transform: translateY(0); }
    80% { transform: translateY(-4px); }
    100% { transform: translateY(0); }
  }
  .bubble {
    position: relative; background: var(--card); border: 1.5px solid var(--line); border-radius: 20px;
    padding: 12px 18px; font-weight: 800; font-size: 15px; box-shadow: var(--shadow); max-width: 560px;
    min-width: 0; overflow-wrap: anywhere;
  }
  h1 { font: inherit; margin: 0; }
  nav {
    display: flex; flex: none; padding: 3px; border: 1.5px solid var(--line);
    border-radius: 99px; background: var(--card); box-shadow: var(--shadow);
  }
  nav a {
    color: var(--ink-2); font-size: 13px; font-weight: 900; text-decoration: none;
    padding: 5px 15px; border-radius: 99px;
  }
  nav a:hover { color: var(--accent-ink); }
  nav a[aria-current] { color: #92384f; background: #ffe7ed; }
  .bubble:before {
    content: ""; position: absolute; left: -9px; top: 50%; margin-top: -8px;
    border: 8px solid transparent; border-left: 0; border-right-color: var(--line);
  }
  .bubble:after {
    content: ""; position: absolute; left: -6.5px; top: 50%; margin-top: -6.5px;
    border: 6.5px solid transparent; border-left: 0; border-right-color: var(--card);
  }
  .bubble small { display: block; font-weight: 700; font-size: 12.5px; color: var(--ink-2); margin-top: 2px; }
  .submit {
    background: var(--accent); color: #fff; border: 0; border-radius: 99px; padding: 9px 16px;
    font-weight: 900; box-shadow: 0 4px 12px rgba(255, 143, 171, .4);
  }

  @media (max-width: 760px) {
    header { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; }
    .brand { grid-row: 1; grid-column: 1; margin-left: 0; }
    nav { grid-row: 1; grid-column: 2; justify-self: end; }
    .mascot { grid-row: 2; width: 76px; height: 76px; }
    .bubble { grid-row: 2; justify-self: start; font-size: 13.5px; padding: 10px 13px; }
    .submit { display: none; }
  }
</style>
