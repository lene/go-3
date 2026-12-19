package go3d.engine

import org.junit.jupiter.api.{Assertions, Test}

class TestSelfPlaySummary:

  private val summary = SelfPlaySummary(
    Seq(GameSummary(10, true, 5000, 2000, 0L, 0L), GameSummary(20, false, 7000, 3000, 0L, 0L)),
    4,
    1_000_000_000L,
    1.5,
    1
  )
  private val options = SelfPlayOptions(5, 0, 2, 4, 1, 1, "models", "out", Device.Cpu, false)
  private val tolerance = 1e-12

  @Test def testCountsTheMovesAndBlackWins(): Unit =
    Assertions.assertEquals(30, summary.moves)
    Assertions.assertEquals(1, summary.blackWins)

  @Test def testTimesArePerSimulation(): Unit =
    // 30 moves of 4 simulations
    Assertions.assertEquals(
      (5000 - 2000 + 7000 - 3000) / 1000.0 / 120,
      summary.engineMicros,
      tolerance
    )
    Assertions.assertEquals((2000 + 3000) / 1000.0 / 120, summary.networkMicros, tolerance)

  @Test def testGamesPerHourAreOfTheWallClockTime(): Unit =
    // 2 games in a second
    Assertions.assertEquals(7200.0, summary.gamesPerHour, tolerance)
    Assertions.assertEquals(0.0, summary.copy(wallNanos = 0).gamesPerHour)

  // two slots: one game from 0 to 10 s, one from 2 to 6 s, then nothing until 10 s
  private val timed = SelfPlaySummary(
    Seq(
      GameSummary(10, true, 0, 0, 0L, 10_000_000_000L),
      GameSummary(10, false, 0, 0, 2_000_000_000L, 6_000_000_000L)
    ),
    4,
    10_000_000_000L,
    1.0,
    2
  )

  @Test def testTailIsTheTimeAfterTheLastStart(): Unit =
    Assertions.assertEquals(8_000_000_000L, timed.tailNanos)
    Assertions.assertEquals(0L, summary.copy(games = Seq.empty).tailNanos)

  @Test def testIdleSlotShareIsWhatTheGamesLeaveOfTheSlots(): Unit =
    // 14 s of games in 2 slots of 10 s
    Assertions.assertEquals(0.3, timed.idleSlotShare, tolerance)
    // no times: no span
    Assertions.assertEquals(0.0, summary.idleSlotShare)
    // 1 game cannot fill 2 slots, and is not counted as leaving one idle
    Assertions.assertEquals(0.0, timed.copy(games = timed.games.take(1)).idleSlotShare, tolerance)

  @Test def testReport(): Unit =
    val lines = summary.report(options, Device.Cpu).linesIterator.toList
    Assertions.assertEquals(
      List(
        "size 5, generation 0, 4 simulations on cpu: 2 games, 30 moves in 1.0 s",
        s"records in ${SelfPlay.recordDir(options)}",
        "7200.0 games per hour, 1.5 positions per network call on average",
        "1 slots: 0.0% of their time idle, the last game started 0.0 s before the end",
        "time per simulation, summed over the games played at the same time: network (waiting " +
          "for the batch included) 0.0 µs, engine 0.1 µs",
        "Black wins 1 of 2 games (50.0%)"
      ),
      lines
    )
