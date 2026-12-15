package go3d

import org.junit.jupiter.api.{Assertions, Test}
import org.scalatest.TryValues.*

class TestGoban:

  @Test def testGameCtorBasic(): Unit =
    val goban = Goban.start(TestSize).success.value
    Assertions.assertEquals(TestSize, goban.size)

  @Test def testMemoryAllocation(): Unit =
    val goban = Goban.start(TestSize).success.value
    Assertions.assertEquals(TestSize + 2, goban.stones.length)
    Assertions.assertEquals(TestSize + 2, goban.stones(0).length)
    Assertions.assertEquals(TestSize + 2, goban.stones(TestSize + 1).length)
    Assertions.assertEquals(TestSize + 2, goban.stones(0)(0).length)
    Assertions.assertEquals(TestSize + 2, goban.stones(TestSize + 1)(TestSize + 1).length)

  @Test def testSentinels(): Unit =
    val goban = Goban.start(TestSize).success.value
    Assertions.assertEquals(Sentinel, goban.stones(0)(0)(0))
    Assertions.assertEquals(Sentinel, goban.stones(TestSize + 1)(TestSize + 1)(TestSize + 1))
    for x <- 1 to TestSize do
      Assertions.assertEquals(Sentinel, goban.stones(x)(0)(0))
      Assertions.assertEquals(Sentinel, goban.stones(x)(TestSize + 1)(TestSize + 1))
      for y <- 1 to TestSize do
        Assertions.assertEquals(Sentinel, goban.stones(x)(y)(0))
        Assertions.assertEquals(Sentinel, goban.stones(x)(y)(TestSize + 1))
        for z <- 1 to TestSize do Assertions.assertEquals(Empty, goban.stones(x)(y)(z))

  @Test def testBoardSizeTooSmall(): Unit =
    Assertions.assertInstanceOf(classOf[BadBoardSize], Goban.start(1).failure.exception)

  @Test def testBoardSizeTooBig(): Unit =
    Assertions.assertInstanceOf(
      classOf[BadBoardSize],
      Goban.start(MaxBoardSize + 2).failure.exception
    )

  @Test def testBoardSizeEven(): Unit =
    Assertions.assertInstanceOf(classOf[BadBoardSize], Goban.start(4).failure.exception)

  @Test def testEmptyBoardAt(): Unit =
    val empty = Goban.start(TestSize).success.value
    for p <- empty.allPositions do Assertions.assertEquals(Empty, empty.at(p))

  @Test def testAtWithIntsOnBorder(): Unit =
    val empty = Goban.start(TestSize).success.value
    for
      x <- 0 to TestSize + 1
      y <- 0 to TestSize + 1 by TestSize + 1
      z <- 0 to TestSize + 1 by TestSize + 1
    do
      Assertions.assertEquals(Sentinel, empty.at(x, y, z))

  @Test def testSetStoneWithMove(): Unit =
    val board = Goban.start(TestSize).success.value.setStone(Move(2, 2, 2, Black))
    Assertions.assertEquals(board.at(Position(2, 2, 2)), Black)

  @Test def testSetStoneWithMoveOutsideBoard(): Unit =
    val empty = Goban.start(TestSize).success.value
    Assertions.assertThrows(
      classOf[RuntimeException],
      () => empty.setStone(Move(TestSize + 2, TestSize + 2, TestSize + 2, Black))
    )

  @Test def testSetStoneWithInts(): Unit =
    val board = Goban.start(TestSize).success.value.setStone(2, 2, 2, Black)
    Assertions.assertEquals(board.at(Position(2, 2, 2)), Black)

  @Test def testSetStoneWithIntsOnBorder(): Unit =
    val empty = Goban.start(TestSize).success.value.setStone(0, 0, 0, Sentinel)
    Assertions.assertEquals(empty.at(0, 0, 0), Sentinel)

  @Test def testSetStoneWithIntsOutsideBoard(): Unit =
    val empty = Goban.start(TestSize).success.value
    Assertions.assertThrows(
      classOf[RuntimeException],
      () => empty.setStone(TestSize + 2, TestSize + 2, TestSize + 2, Black)
    )

  @Test def testSetStoneAtOccupiedPositionFails(): Unit =
    val board = Goban.start(TestSize).success.value.setStone(Move(2, 2, 2, Black))
    Assertions.assertInstanceOf(
      classOf[PositionOccupied],
      board.checkValid(Move(2, 2, 2, White)).failure.exception
    )

  @Test def testSetStoneOutsideBoardFails(): Unit =
    val empty = Goban.start(TestSize).success.value
    Assertions.assertInstanceOf(
      classOf[OutsideBoard],
      empty.checkValid(Move(TestSize + 1, 2, 2, White)).failure.exception
    )
    Assertions.assertInstanceOf(
      classOf[OutsideBoard],
      empty.checkValid(Move(2, TestSize + 1, 2, White)).failure.exception
    )
    Assertions.assertInstanceOf(
      classOf[OutsideBoard],
      empty.checkValid(Move(2, 2, TestSize + 1, White)).failure.exception
    )

  @Test def testMoveBelowTheBoardIsOutsideBoard(): Unit =
    val empty = Goban.start(TestSize).success.value
    for
      coordinate <- List(0, -1, -2, Int.MinValue)
      move <- List(
        Move(coordinate, 2, 2, White),
        Move(2, coordinate, 2, White),
        Move(2, 2, coordinate, White)
      )
    do Assertions.assertInstanceOf(classOf[OutsideBoard], empty.checkValid(move).failure.exception)

  @Test def testSetStoneLeavesTheBoardUnchanged(): Unit =
    val original = Goban.start(TestSize).success.value
    val changed = original.setStone(1, 1, 1, Black)
    Assertions.assertEquals(Empty, original.at(1, 1, 1))
    Assertions.assertEquals(Black, changed.at(1, 1, 1))

  @Test def testSetStoneSharesTheRowsItDoesNotChange(): Unit =
    val original = Goban.start(TestSize).success.value
    val changed = original.setStone(1, 1, 1, Black)
    Assertions.assertSame(original.stones(2), changed.stones(2))
    Assertions.assertSame(original.stones(1)(2), changed.stones(1)(2))
    Assertions.assertNotSame(original.stones(1)(1), changed.stones(1)(1))

  @Test def testTabulateFillsTheBoardInsideItsBorder(): Unit =
    val goban = Goban.tabulate(TestSize)((x, y, z) => if x == y && y == z then Black else White)
      .success
      .value
    Assertions.assertEquals(Black, goban.at(2, 2, 2))
    Assertions.assertEquals(White, goban.at(1, 2, 3))
    Assertions.assertEquals(Sentinel, goban.at(0, 0, 0))
    Assertions.assertEquals(Sentinel, goban.at(TestSize + 1, 1, 1))

  @Test def testTabulateFailsForABadSize(): Unit =
    Assertions.assertInstanceOf(
      classOf[BadBoardSize],
      Goban.tabulate(4)((_, _, _) => Empty).failure.exception
    )

  @Test def testSetListOfStones(): Unit =
    val goban = setListOfStones(TestSize, CaptureMoves.dropRight(1))
    for move <- CaptureMoves.dropRight(1) do
      Assertions.assertEquals(
        move.color,
        goban.at(move.position),
        move.toString + "\n" + goban.toString
      )

  @Test def testFromStrings(): Unit =
    val goban = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             |   |"""
    ))
    checkStonesOnBoard(
      goban,
      List(
        Move(2, 1, 1, Black),
        Move(1, 2, 1, Black),
        Move(3, 2, 1, Black),
        Move(2, 3, 1, Black),
        Move(2, 2, 2, Black)
      )
    )

  @Test def testEqualGobansAreEqual(): Unit =
    val goban1 = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             |   |"""
    ))
    val goban2 = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             |   |"""
    ))
    Assertions.assertEquals(goban1, goban2)

  @Test def testUnequalGobansAreNotEqual(): Unit =
    val goban1 = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             |   |"""
    ))
    val goban2 = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             | @ |"""
    ))
    Assertions.assertNotEquals(goban1, goban2)

  @Test def testGobansIsNotEqualToSomethingDifferent(): Unit =
    val goban1 = fromStrings(Map(
      1 -> """ @ |
             |@ @
             | @ """,
      2 -> """   |
             | @ |
             |   |"""
    ))
    Assertions.assertNotEquals(goban1, "some random thing")

  @Test def testGobansOfDifferentSizesAreNotEqual(): Unit =
    Assertions.assertNotEquals(Goban.start(3).success.value, Goban.start(5).success.value)

  @Test def testDifferenceOfGobansOfDifferentSizesFails(): Unit =
    val small = Goban.start(3).success.value
    val big = Goban.start(5).success.value
    Assertions.assertThrows(classOf[RuntimeException], () => small - big)

  @Test def testNumLibertiesOfEmptyIsZero(): Unit =
    val goban = Goban.start(3).success.value.setStone(Move(2, 2, 2, Black))
    Assertions.assertEquals(0, goban.numLiberties(Empty))

  @Test def testNumLibertiesAllNeighborsFreeBlack(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          | @ |
          |   |"""
    ))
    Assertions.assertEquals(6, goban.numLiberties(Set(Position(2, 2, 2))))

  @Test def testNumLibertiesAllNeighborsFreeWhite(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          | O |
          |   |"""
    ))
    Assertions.assertEquals(6, goban.numLiberties(Set(Position(2, 2, 2))))

  @Test def testNumLibertiesAllNeighborsFreeOnFace(): Unit =
    val goban = fromStrings(Map(
      1 ->
        """   |
          | @ |
          |   |"""
    ))
    Assertions.assertEquals(5, goban.numLiberties(Set(Position(2, 2, 1))))

  @Test def testNumLibertiesAllNeighborsFreeOnEdge(): Unit =
    val goban = fromStrings(Map(
      1 ->
        """   |
          |@  |
          |   |"""
    ))
    Assertions.assertEquals(4, goban.numLiberties(Set(Position(2, 1, 1))))

  @Test def testNumLibertiesAllNeighborsFreeInCorner(): Unit =
    val goban = fromStrings(Map(
      1 ->
        """@   |
          |   |
          |   |"""
    ))
    Assertions.assertEquals(3, goban.numLiberties(Set(Position(1, 1, 1))))

  @Test def testNumLibertiesOfFriendlyNeighborsAdded(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          |@@ |
          |   |"""
    ))
    Assertions.assertEquals(9, goban.numLiberties(Set(Position(2, 2, 2), Position(1, 2, 2))))

  @Test def testNumLibertiesOfFriendlyAndOpponentNeighborsAdded(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          |@@O|
          |   |"""
    ))
    Assertions.assertEquals(8, goban.numLiberties(Set(Position(2, 2, 2), Position(1, 2, 2))))
    Assertions.assertEquals(4, goban.numLiberties(Set(Position(3, 2, 2))))

  @Test def testNumLibertiesWithSeparateArea(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """  @|
          |@@O|
          |   |"""
    ))
    Assertions.assertEquals(8, goban.numLiberties(Set(Position(2, 2, 2), Position(1, 2, 2))))
    Assertions.assertEquals(3, goban.numLiberties(Set(Position(3, 2, 2))))
    Assertions.assertEquals(3, goban.numLiberties(Set(Position(3, 1, 2))))

  @Test def testNumLibertiesTotal1Stone(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          | @ |
          |   |"""
    ))
    Assertions.assertEquals(6, goban.numLiberties(Black))
    Assertions.assertEquals(0, goban.numLiberties(White))

  @Test def testNumLibertiesTotal2DifferentStones(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          | @O|
          |   |"""
    ))
    Assertions.assertEquals(5, goban.numLiberties(Black))
    Assertions.assertEquals(4, goban.numLiberties(White))

  @Test def testNumLiberties3SeparateAreas(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """  @|
          |@@O|
          |   |"""
    ))
    Assertions.assertEquals(10, goban.numLiberties(Black))
    Assertions.assertEquals(3, goban.numLiberties(White))

  @Test def testFreeNeighbors1Stone(): Unit =
    val goban = fromStrings(Map(
      2 ->
        """   |
          | @ |
          |   |"""
    ))
    Assertions.assertEquals(
      Set(
        Position(1, 2, 2),
        Position(2, 2, 1),
        Position(2, 1, 2),
        Position(2, 2, 3),
        Position(2, 3, 2),
        Position(3, 2, 2)
      ),
      goban.neighbors(Black)
    )
