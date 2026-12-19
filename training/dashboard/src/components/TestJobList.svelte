<script lang="ts">
  import { jobResult } from "../lib/evaluation";
  import { isActive } from "../lib/format";
  import { isOpen, remember } from "../lib/folds.svelte";
  import type { TestsView } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    view: TestsView | null;
    error: string | null;
    onstop: (jobId: string) => void;
  }

  let { view, error, onstop }: Props = $props();
</script>

{#if view?.jobs.length || error}
  <section>
    <h2>Test matches</h2>
    <Help panel="test matches">
      <p>
        The test matches of this dashboard, newest first, with their result so far; a running one
        can be stopped. A match on a server lists its games, each with the command that replays it.
      </p>
    </Help>
    {#if error}<p class="error">{error}</p>{/if}
    {#each view?.jobs ?? [] as job (job.job_id)}
      {#if isActive(job)}
        <button class="danger" onclick={() => onstop(job.job_id)}>stop</button>
      {/if}
      <details
        open={isOpen(`test-${job.job_id}`, isActive(job))}
        ontoggle={remember(`test-${job.job_id}`)}
      >
        <summary>{job.description}: <strong>{job.state}</strong>, {jobResult(job)}</summary>
        {#if job.error}<pre class="error">{job.error}</pre>{/if}
        {#if job.games.length}
          <p>
            Replay a game: serve the saved games with <code>{view?.replay_server}</code> in the
            repository root, then:
          </p>
          <table>
            <thead>
              <tr><th>game</th><th>id</th><th>generation</th><th>result</th><th>replay</th></tr>
            </thead>
            <tbody>
              {#each job.games as game (game.game_id)}
                <tr>
                  <td>{game.number}</td>
                  <td>{game.game_id}</td>
                  <td>{game.player_is_black ? "Black" : "White"}</td>
                  <td>{game.player_won === null ? "playing" : game.player_won ? "won" : "lost"}</td>
                  <td><code>{game.replay}</code></td>
                </tr>
              {/each}
            </tbody>
          </table>
        {/if}
        {#if job.lines.length}<pre>{job.lines.join("\n")}</pre>{/if}
      </details>
    {/each}
  </section>
{/if}
