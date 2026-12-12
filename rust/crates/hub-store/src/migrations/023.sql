CREATE TABLE IF NOT EXISTS budget_stops(
  category TEXT NOT NULL, month_from TEXT NOT NULL, PRIMARY KEY(category, month_from));
CREATE VIEW IF NOT EXISTS budget_versions AS
  SELECT b.*, s.category IS NOT NULL AS removed
  FROM budgets b LEFT JOIN budget_stops s USING(category, month_from);

-- Give an inherited limit its own boundary. Keep an existing version intact.
CREATE TRIGGER IF NOT EXISTS budget_stop AFTER INSERT ON budget_stops BEGIN
  INSERT INTO budgets(category, month_from, amount_cents, rollover)
    VALUES(NEW.category, NEW.month_from, 0, 0) ON CONFLICT DO NOTHING;
END;
CREATE TRIGGER IF NOT EXISTS budget_resume AFTER UPDATE OF amount_cents, rollover ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=NEW.category AND month_from=NEW.month_from;
END;
CREATE TRIGGER IF NOT EXISTS budget_move AFTER UPDATE OF category ON budgets BEGIN
  UPDATE budget_stops SET category=NEW.category WHERE category=OLD.category AND month_from=OLD.month_from;
END;
CREATE TRIGGER IF NOT EXISTS budget_drop AFTER DELETE ON budgets BEGIN
  DELETE FROM budget_stops WHERE category=OLD.category AND month_from=OLD.month_from;
END;
