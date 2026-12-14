<script lang="ts">
  import type { Job } from "../lib/types";

  interface Props {
    jobs: Job[];
    error: string | null;
  }

  let { jobs, error }: Props = $props();
</script>

{#if jobs.length || error}
  <section>
    <h2>Launches</h2>
    {#if error}<p class="error">{error}</p>{/if}
    {#each jobs as job (job.job_id)}
      <details open={job.state === "queued" || job.state === "running"}>
        <summary>
          {job.description}: <strong>{job.state}</strong>
          {#if job.run_id}, run {job.run_id}{/if}
        </summary>
        {#if job.error}<p class="error">{job.error}</p>{/if}
        {#if job.lines.length}<pre>{job.lines.join("\n")}</pre>{/if}
      </details>
    {/each}
  </section>
{/if}
