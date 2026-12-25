### Fix: the composer fixture test no longer fails when its first read holds no prompt

- Why: `test_the_composer_fixture_waits_for_its_start_delay_before_drawing` read the terminal once, and failed when that
  read held only the terminal setup.
- It now reads until the prompt is drawn. Test only; nothing changes for users or agents.
