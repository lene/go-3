<script lang="ts">
  import { canCancel, time, usd } from "../lib/format";
  import { isOpen, remember } from "../lib/folds.svelte";
  import type { Job } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    jobs: Job[];
    error: string | null;
    queueError: string | null;
    cancelError: string | null;
    oncancel: (queueId: string) => void;
  }

  let { jobs, error, queueError, cancelError, oncancel }: Props = $props();
</script>

{#if jobs.length || error || queueError || cancelError}
  <section>
    <h2>Launches and generation 0</h2>
    <Help panel="launches">
      <p>
        The launches and relaunches of this dashboard, newest first, with the lines cloud.py
        reported, the jobs that create a size's generation 0, and the launches that wait in the
        bucket's queue for their size's host to end.
        Every dashboard shows the queue and can cancel a waiting launch; its watcher starts the
        oldest one of a size once the size is free.
      </p>
    </Help>
    {#if error}<p class="error">{error}</p>{/if}
    {#if queueError}<p class="error">queue: {queueError}</p>{/if}
    {#if cancelError}<p class="error">cancel: {cancelError}</p>{/if}
    {#each jobs as job (job.job_id)}
      {#if canCancel(job)}
        <button class="danger" onclick={() => job.queue_id && oncancel(job.queue_id)}>cancel</button>
      {/if}
      <details
        open={isOpen(
          `job-${job.job_id}`,
          job.state === "queued" || job.state === "running" || job.state === "waiting",
        )}
        ontoggle={remember(`job-${job.job_id}`)}
      >
        <summary>
          {job.description}: <strong>{job.state}</strong>
          {#if job.run_id}, run {job.run_id}{/if}
          {#if job.state === "waiting"}
            since {time(job.queued_at)}, at most {usd(job.reserved_usd)}
          {/if}
        </summary>
        {#if job.error}<p class="error">{job.error}</p>{/if}
        {#if job.lines.length}<pre>{job.lines.join("\n")}</pre>{/if}
      </details>
    {/each}
  </section>
{/if}
