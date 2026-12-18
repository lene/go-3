package go3d.engine

import org.junit.jupiter.api.{Assertions, Test}

class TestVersusOptions:

  /** The required options: `size`, `generation` and `opponent`. */
  private def options(size: String, generation: String, opponent: String*): Seq[String] =
    Seq("--size", size, "--generation", generation) ++ opponent.flatMap(Seq("--opponent", _))

  private val required = options("5", "2", "closestToCenter")

  private def failure(args: Seq[String]): String =
    VersusOptions.parse(args).fold(identity, options => Assertions.fail(options.toString))

  @Test def testDefaults(): Unit =
    val bot = Opponent.Strategies(Seq("closestToCenter"))
    Assertions.assertEquals(
      Right(VersusOptions(5, 2, bot, 10, 200, 1L, 32, "models", Device.Cuda)),
      VersusOptions.parse(required)
    )

  @Test def testEveryOption(): Unit =
    // as training/go3d_training/evaluation.py builds them for an engine test match: keep in sync
    val args = "--size 7 --generation 3 --opponent 0 --games 4 --simulations 50 --seed -7 " +
      "--parallel 4 --model-store /store/models --device cpu"
    Assertions.assertEquals(
      Right(VersusOptions(
        7,
        3,
        Opponent.Generation(0),
        4,
        50,
        -7L,
        4,
        "/store/models",
        Device.Cpu
      )),
      VersusOptions.parse(args.split(" ").toSeq)
    )

  @Test def testStrategiesAreSplitAtCommas(): Unit =
    val args = required.dropRight(1) :+ "closestToCenter,maximizeOwnLiberties"
    Assertions.assertEquals(
      Right(Opponent.Strategies(Seq("closestToCenter", "maximizeOwnLiberties"))),
      VersusOptions.parse(args).map(_.opponent)
    )

  @Test def testOpponentArgumentIsWhatParses(): Unit =
    Seq("0", "12", "random", "closestToCenter,prioritiseCapture").foreach { argument =>
      Assertions.assertEquals(Right(argument), Opponent.parse(argument).map(_.argument))
    }

  @Test def testEmptyStrategyIsRefused(): Unit =
    Seq("", ",", "closestToCenter,", " ").foreach { argument =>
      val message = failure(required.dropRight(1) :+ argument)
      Assertions.assertTrue(message.contains("opponent"), message)
    }

  @Test def testGenerationThatIsTooLargeIsRefused(): Unit =
    val message = failure(required.dropRight(1) :+ "99999999999")
    Assertions.assertTrue(message.contains("too large"), message)

  @Test def testGenerationCannotPlayItself(): Unit =
    val message = failure(required.dropRight(1) :+ "2")
    Assertions.assertTrue(message.contains("cannot play itself"), message)

  @Test def testGenerationZeroPlays(): Unit =
    val args = options("5", "0", "random")
    Assertions.assertEquals(Right(0), VersusOptions.parse(args).map(_.generation))
    val negative = failure(options("5", "-1", "random"))
    Assertions.assertTrue(negative.contains("generation"), negative)

  @Test def testOddGamesWouldGiveOneSideMoreGamesAsBlack(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--games", "9")).contains("even"))
    Assertions.assertTrue(failure(required ++ Seq("--games", "0")).contains("games"))

  @Test def testSizesElevenAndThirteenArePlayed(): Unit =
    Seq(11, 13).foreach { size =>
      Assertions.assertEquals(
        Right(size),
        VersusOptions.parse(options(size.toString, "0", "random")).map(_.size)
      )
    }

  @Test def testSizeThatIsNotATrainingSizeIsRefused(): Unit =
    val message = failure(options("15", "1", "0"))
    Assertions.assertTrue(message.contains("size must be one of 5, 7, 9, 11, 13"), message)

  @Test def testNoSimulationsOrParallelGames(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--simulations", "0")).contains("simulations"))
    Assertions.assertTrue(failure(required ++ Seq("--parallel", "0")).contains("parallel"))

  @Test def testUnknownDeviceOrMissingOpponent(): Unit =
    Assertions.assertTrue(failure(required ++ Seq("--device", "tpu")).contains("tpu"))
    val missing = failure(options("5", "1"))
    Assertions.assertTrue(missing.contains("opponent"), missing)
