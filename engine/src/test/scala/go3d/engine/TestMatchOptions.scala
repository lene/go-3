package go3d.engine

import org.junit.jupiter.api.{Assertions, Test}

class TestMatchOptions:

  private val required = Seq("--size", "5", "--generation", "1")

  private def failure(args: Seq[String]): String =
    MatchOptions.parse(args).fold(identity, options => Assertions.fail(options.toString))

  @Test def testDefaults(): Unit =
    Assertions.assertEquals(
      Right(MatchOptions(5, 1, 100, 200, 55, 1L, 32, "models", Device.Cuda, false, None)),
      MatchOptions.parse(required)
    )

  @Test def testEveryOption(): Unit =
    val args = required ++ Seq("--games", "10", "--simulations", "50", "--threshold", "6") ++
      Seq("--seed", "-7", "--parallel", "4", "--model-store", "m", "--device", "cpu") ++
      Seq("--resume")
    Assertions.assertEquals(
      Right(MatchOptions(5, 1, 10, 50, 6, -7L, 4, "m", Device.Cpu, true, None)),
      MatchOptions.parse(args)
    )

  @Test def testOptionsOfThePromotionLoop(): Unit =
    // as training/go3d_training/loop.py `command` builds them for a MatchStep: keep in sync
    val loop = "--size 5 --generation 1 --games 100 --threshold 55 --seed 3 --simulations 200 " +
      "--parallel 32 --model-store /store/models --device cuda --resume --komi=-2.5"
    val komi = Some(-2.5)
    Assertions.assertEquals(
      Right(MatchOptions(5, 1, 100, 200, 55, 3L, 32, "/store/models", Device.Cuda, true, komi)),
      MatchOptions.parse(loop.split(" ").toSeq)
    )

  @Test def testKomiIsTheCandidatesByDefaultAndAHalfInteger(): Unit =
    Assertions.assertEquals(Right(None), MatchOptions.parse(required).map(_.komi))
    Seq(Seq("--komi=-13.5"), Seq("--komi", "-13.5")).foreach { komi =>
      Assertions.assertEquals(Right(Some(-13.5)), MatchOptions.parse(required ++ komi).map(_.komi))
    }
    Seq("2", "125.5").foreach { komi =>
      val message = failure(required ++ Seq("--komi", komi))
      Assertions.assertTrue(message.contains("komi must be a half-integer"), message)
    }

  @Test def testOpponentIsTheGenerationBefore(): Unit =
    Assertions.assertEquals(
      Right(2),
      MatchOptions.parse(Seq("--size", "5", "--generation", "3"))
        .map(_.opponent)
    )

  @Test def testGenerationZeroHasNoOpponent(): Unit =
    val message = failure(Seq("--size", "5", "--generation", "0"))
    Assertions.assertTrue(message.contains("generation"), message)

  @Test def testOddGamesWouldGiveOneSideMoreGamesAsBlack(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--games", "9")).contains("even"))
    Assertions.assertTrue(failure(required ++ Seq("--games", "0")).contains("games"))

  @Test def testThresholdMustLeaveAWayToBePromoted(): Unit =
    val all = failure(required ++ Seq("--games", "10", "--threshold", "10"))
    Assertions.assertTrue(all.contains("threshold"), all)
    Assertions.assertTrue(failure(required ++ Seq("--threshold", "-1")).contains("threshold"))
    // the default threshold needs more games than these
    Assertions.assertTrue(failure(required ++ Seq("--games", "10")).contains("threshold"))

  @Test def testUsageNamesTheSizes(): Unit =
    Assertions.assertTrue(MatchOptions.Usage.contains("--size 5|7|9|11|13   board size"))

  @Test def testSizesSevenToThirteen(): Unit =
    Seq(7, 9, 11, 13).foreach { size =>
      Assertions.assertEquals(
        Right(size),
        MatchOptions.parse(Seq("--size", size.toString, "--generation", "1")).map(_.size)
      )
    }

  @Test def testSizeThatTheMatchDoesNotPlayNamesTheSizesItPlays(): Unit =
    val message = failure(Seq("--size", "15", "--generation", "1"))
    Assertions.assertTrue(message.contains("size must be one of 5, 7, 9, 11, 13"), message)

  @Test def testNoSimulationsOrParallelGames(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--simulations", "0")).contains("simulations"))
    Assertions.assertTrue(failure(required ++ Seq("--parallel", "0")).contains("parallel"))

  @Test def testUnknownDeviceOrOption(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--device", "tpu")).contains("tpu"))
    Assertions.assertTrue(failure(required ++ Seq("--noise", "4.5")).contains("noise"))

  @Test def testHelp(): Unit =
    Assertions.assertTrue(MatchOptions.asksForHelp(Seq("--help")))
    Assertions.assertFalse(MatchOptions.asksForHelp(required))
