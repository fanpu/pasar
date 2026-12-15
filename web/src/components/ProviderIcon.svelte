<script lang="ts">
  // Official full-colour marks, taken from huggingface.co and modal.com.
  import hf from "../assets/providers/hf.svg";
  import modal from "../assets/providers/modal.svg";

  const LOGOS: Record<string, { title: string; src: string }> = {
    modal: { title: "Modal", src: modal },
    hf: { title: "Hugging Face", src: hf },
  };
  let { provider }: { provider: string } = $props();
  const logo = $derived(LOGOS[provider]);
</script>

{#if logo}
  <img class="provider" src={logo.src} alt={logo.title} title={logo.title} />
{:else}
  <span class="provider unknown" title={provider}>{provider.slice(0, 2)}</span>
{/if}

<style>
  .provider {
    display: inline-block; width: 1.3em; height: 1em; object-fit: contain;
    vertical-align: -0.15em; margin-right: 0.4em;
  }
  .unknown { font-size: 0.75em; text-align: center; color: inherit; opacity: 0.7; }
</style>
