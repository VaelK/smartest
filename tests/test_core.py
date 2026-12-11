# tests/test_core.py

"""Tests de la fonction scan (arrêt à la première erreur + reprise)."""

import linecache
import os
from pathlib import Path

import pytest

import straightest.core as core
from straightest.core import scan


@pytest.fixture(autouse=True)
def isolated_checkpoints(tmp_path, monkeypatch):
    """Chaque test a son propre dossier de checkpoints, vide."""
    monkeypatch.setattr(core, "CHECKPOINT_DIR", tmp_path)
    yield


# --- Fonctions scannées ------------------------------------------------------


def sample(x):
    total = 0
    for i in range(x):
        total += i
    return total


def broken(x):
    a = x + 1
    b = a / 0
    c = b * 2
    return c


def bare_return(x, y=0):
    z = x + y
    return


def with_docstring(x):
    """Docstring de la fonction."""
    return x * 2


SEEN = []


def grab(x):
    a = x + 1
    SEEN.append(a)
    raise RuntimeError("toujours")


TEST_FLAG = "straightest_TEST_FLAG"


def guarded(x):
    a = x + 1
    if os.environ.get(TEST_FLAG) != "go":
        raise ValueError("attente")
    return a


@pytest.fixture(autouse=True)
def reset_globals():
    SEEN.clear()
    os.environ.pop(TEST_FLAG, None)
    yield


# --- Exécution à froid --------------------------------------------------------


def test_scan_nominal():
    result = scan(sample, 5)
    assert result.ok
    assert result.return_value == 10
    # total = 0 | bloc for (2 lignes physiques = 1 instruction) | return
    assert len(result.lines) == 3
    assert result.stopped_at is None
    assert result.checkpoint_path is None  # pas d'erreur -> pas de checkpoint


def test_scan_s_arrete_a_la_premiere_erreur():
    result = scan(broken, 1)
    assert not result.ok
    # a = x + 1 (OK), puis b = a / 0 (erreur) : on ne va pas plus loin
    assert len(result.lines) == 2
    assert isinstance(result.lines[1].error, ZeroDivisionError)
    # Lignes ABSOLUES dans le fichier : b = a / 0 est 2 lignes sous le def
    ligne_broken = broken.__code__.co_firstlineno
    assert result.stopped_at == ligne_broken + 2
    assert result.lines[0].start_line == ligne_broken + 1
    assert result.lines[0].end_line == ligne_broken + 1
    assert result.lines[1].source_file == broken.__code__.co_filename
    assert result.source_file == broken.__code__.co_filename
    assert result.return_value is None
    # Un checkpoint a bien été écrit
    assert result.checkpoint_path is not None
    assert Path(result.checkpoint_path).exists()


def test_ligne_signalee_correspond_au_fichier():
    """Vérification forte : la ligne signalée contient bien ce code, dans le fichier."""
    result = scan(broken, 1)
    reported = result.lines[1].start_line
    with open(result.source_file, encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert lines[reported - 1].strip() == "b = a / 0"


def test_lignes_absolues_avec_decorateur():
    """Le snippet commence au 1er décorateur : le décalage doit être géré."""
    def noop(f):
        return f

    @noop
    def decorated(x):
        a = x + 1
        b = a / 0
        return b

    result = scan(decorated, 1)
    assert not result.ok
    reported = result.lines[1].start_line
    with open(result.source_file, encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert lines[reported - 1].strip() == "b = a / 0"


def test_scan_lie_les_arguments_et_valeurs_par_defaut():
    result = scan(bare_return, 1, y=2)
    assert result.ok
    assert result.return_value is None


def test_scan_return_nu():
    result = scan(bare_return, 3)
    assert result.ok
    assert result.return_value is None


def test_scan_docstring():
    result = scan(with_docstring, 21)
    assert result.ok
    assert result.return_value == 42


# --- Reprise -------------------------------------------------------------------


def test_reprise_reexecute_la_ligne_fautive_avec_les_variables_sauvegardees():
    # 1er scan : a = 1 + 1 -> SEEN=[2], erreur sur raise, checkpoint
    first = scan(grab, 1)
    assert not first.ok
    assert SEEN == [2]
    assert first.checkpoint_path is not None

    # 2e scan avec d'autres arguments : reprise à la ligne raise,
    # la ligne `a = x + 1` n'est PAS réexécutée (les arguments de l'appel
    # sont ignorés pendant la reprise).
    second = scan(grab, 100)
    assert second.resumed
    assert SEEN == [2]  # inchangé : seule la ligne fautive a été réexécutée
    assert [line.source for line in second.lines] == [
        'raise RuntimeError("toujours")'
    ]
    assert not second.ok


def test_reprise_puis_redemarrage_complet_si_tout_passe():
    first = scan(guarded, 1)
    assert not first.ok
    # Ligne ABSOLUE : début du bloc if (2 lignes physiques = 1 instruction),
    # 2 lignes sous le def de guarded
    assert first.stopped_at == guarded.__code__.co_firstlineno + 2

    os.environ[TEST_FLAG] = "go"  # la ligne fautive va maintenant passer
    second = scan(guarded, 1)
    # Reprise réussie -> redémarrage à froid avec les arguments de l'appel
    assert second.resumed
    assert second.ok
    assert second.return_value == 2
    assert second.stopped_at is None
    # La mémoire préchargée a été supprimée
    assert not core.CHECKPOINT_DIR.exists() or not list(core.CHECKPOINT_DIR.iterdir())


def test_redemarrage_a_froid_peut_recreer_un_checkpoint():
    first = scan(guarded, 1)
    assert not first.ok

    os.environ[TEST_FLAG] = "go"
    second = scan(guarded, 1)  # reprise OK -> redémarrage à froid
    assert second.ok

    del os.environ[TEST_FLAG]  # le nouveau passage à froid échoue à nouveau
    third = scan(guarded, 1)
    assert not third.resumed  # pas de checkpoint au moment de l'appel
    assert not third.ok
    assert third.checkpoint_path is not None


# --- Détail des AssertionError sur '==' -----------------------------------------


def check_value(x):
    total = x * 2
    assert total == 10


def check_message(x):
    total = x * 2
    assert total == 10, f"total vaut {total}"


def check_chain(x):
    a = x
    b = x + 1
    assert a == b == 10


def check_not_comparison(x):
    total = x * 2
    assert total > 10


def check_not_assert(x):
    total = x * 2
    if total != 10:
        raise AssertionError("pas un assert")


def test_assert_egalite_detaille_les_deux_cotes():
    result = scan(check_value, 3)  # total = 6, donc 6 == 10 échoue
    assert not result.ok
    last = result.lines[-1]
    assert isinstance(last.error, AssertionError)
    assert last.assertion is not None
    (comp,) = last.assertion
    assert comp.operator == "=="
    assert (comp.left_source, comp.left_value) == ("total", 6)
    assert (comp.right_source, comp.right_value) == ("10", 10)


def test_assert_detail_visible_dans_str():
    result = scan(check_value, 3)
    text = str(result)
    assert "failed '==' comparison" in text
    assert "total = 6" in text
    assert "10 = 10" in text


def test_assert_avec_message_detaille_quand_meme():
    result = scan(check_message, 3)
    last = result.lines[-1]
    assert "total vaut 6" in repr(last.error)
    assert last.assertion is not None
    assert last.assertion[0].left_value == 6


def test_assert_chaine_donne_toutes_les_paires():
    result = scan(check_chain, 3)  # 3 == 4 == 10 : deux paires en échec
    last = result.lines[-1]
    assert last.assertion is not None
    assert len(last.assertion) == 2
    assert (last.assertion[0].left_source, last.assertion[0].right_source) == ("a", "b")
    assert (last.assertion[1].left_source, last.assertion[1].right_source) == ("b", "10")


def test_detail_pour_les_operateurs_non_egalite():
    # assert avec > : désormais détaillé, avec l'opérateur correspondant
    result = scan(check_not_comparison, 3)  # total = 6, donc 6 > 10 échoue
    last = result.lines[-1]
    assert last.assertion is not None
    assert last.assertion[0].operator == ">"

    result = scan(check_not_assert, 3)  # AssertionError levée à la main
    assert result.lines[-1].assertion is None


def test_cote_non_evaluable_ne_casse_pas_le_scan():
    def weird(x):
        del_true = x
        assert del_true == 1

    result = scan(weird, 1)  # 1 == 1 passe : pas d'erreur
    assert result.ok

    def missing(x):
        y = x + 1
        assert zzz == y  # zzz n'existe pas : NameError, pas AssertionError

    result = scan(missing, 1)
    assert isinstance(result.lines[-1].error, NameError)
    assert result.lines[-1].assertion is None


# --- Invalidation par hash et purge --------------------------------------------


def _make_evolving(body_line):
    """Fabrique une fonction `evolving` par exec, avec un source récupérable.

    Deux appels avec body_line différent donnent deux fonctions de même
    nom mais de source différent (donc de hash différent).
    """
    src = f"def evolving(x):\n    {body_line}\n    raise ValueError('boom')\n"
    linecache.cache["<evolving>"] = (len(src), None, src.splitlines(True), "<evolving>")
    namespace = {"__name__": __name__}
    exec(compile(src, "<evolving>", "exec"), namespace)
    return namespace["evolving"]


def test_changement_de_source_invalide_le_checkpoint():
    func_v1 = _make_evolving("a = x + 1")
    first = scan(func_v1, 1)
    assert not first.ok
    assert Path(first.checkpoint_path).exists()

    # Même nom de fonction, source différent -> hash différent
    func_v2 = _make_evolving("a = x + 2")
    second = scan(func_v2, 1)
    # Le checkpoint est ignoré : run à froid depuis le début
    assert not second.resumed
    assert second.lines[0].source == "a = x + 2"
    assert len(second.lines) == 2  # a = ... puis raise : repartie du début


def test_purge_apres_execution_sans_erreur():
    first = scan(guarded, 1)
    assert not first.ok
    checkpoint = Path(first.checkpoint_path)
    assert checkpoint.exists()

    os.environ[TEST_FLAG] = "go"
    second = scan(guarded, 1)  # reprise puis run à froid complets
    assert second.ok
    assert second.checkpoint_path is None  # purge : plus de checkpoint
    assert not checkpoint.exists()


def test_purge_si_le_checkpoint_est_tout_de_suite_obsolete():
    # Un checkpoint d'une autre version du code est purgé avant le run à froid
    func_v1 = _make_evolving("a = x + 1")
    first = scan(func_v1, 1)
    assert Path(first.checkpoint_path).exists()

    import hashlib
    import inspect
    import textwrap

    from straightest.core import _checkpoint_path, _load_checkpoint

    func_v2 = _make_evolving("a = x + 2")
    assert _checkpoint_path(f"{func_v2.__module__}.{func_v2.__qualname__}") == Path(
        first.checkpoint_path
    )
    scan(func_v2, 1)  # échoue aussi, mais après purge de l'ancien fichier

    # Le fichier restant est bien le checkpoint de la v2 : il se charge avec
    # le hash de la v2 et contient a = 3 (a = x + 2 avec x = 1)
    source_v2 = textwrap.dedent(inspect.getsource(func_v2))
    hash_v2 = hashlib.sha256(source_v2.encode("utf-8")).hexdigest()
    data = _load_checkpoint(
        _checkpoint_path(f"{func_v2.__module__}.{func_v2.__qualname__}"),
        f"{func_v2.__module__}.{func_v2.__qualname__}",
        hash_v2,
    )
    assert data is not None
    assert data["namespace"]["a"] == 3


# --- Erreurs d'appel ------------------------------------------------------------


def test_scan_rejette_les_non_fonctions():
    with pytest.raises(TypeError):
        scan("pas une fonction")
    with pytest.raises(TypeError):
        scan(42)


def test_scan_rejette_les_fonctions_async():
    async def af():
        pass

    with pytest.raises(TypeError):
        scan(af)


# --- Mode fichier entier : scan() sans fonction -------------------------------

FILE_FLAG = "STRAIGHTEST_FILE_FLAG"

SCRIPT_FAIL = '''\
import os
from straightest.core import scan

scan()

a = 1
b = a / 0
AFTER = "executed"
print("END_REACHED")
'''

SCRIPT_GUARD = '''\
import os
from straightest.core import scan

scan()

a = os.environ.get("STRAIGHTEST_FILE_FLAG") + "!"
print("END_REACHED", a)
'''


def _run_script(tmp_path, script, extra_env=None):
    """Write and run a script using scan(), as a real module (subprocess)."""
    script_path = tmp_path / "script_under_scan.py"
    script_path.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(core.__file__).resolve().parent.parent)
    env["STRAIGHTEST_CHECKPOINT_DIR"] = str(tmp_path / "checkpoints")
    env.pop(FILE_FLAG, None)
    env.update(extra_env or {})
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
    )
    return proc


def test_scan_sans_fonction_scanne_le_fichier_appelant(tmp_path):
    proc = _run_script(tmp_path, SCRIPT_FAIL)
    out = proc.stdout
    # Le programme s'arrête avec le code d'erreur du scan
    assert proc.returncode == 1
    # Arrêt sur la division par zéro : ligne de `b = a / 0` (ligne 7 du script)
    assert "STOPPED at" in out
    assert "script_under_scan.py:7" in out
    # Les imports au-dessus de l'appel sont sautés, mais utilisables :
    # la ligne `a = 1` est bien scannée, les imports non
    assert "a = 1" in out
    assert "import os" not in out  # import sauté (déjà traité)
    # L'appel scan() lui-même n'est pas réexécuté (pas de récursion) :
    assert out.count("Scan of") == 1
    # Rien après la ligne fautive n'a été exécuté
    assert "END_REACHED" not in out


def test_scan_fichier_entier_reprend_apres_correction(tmp_path, monkeypatch):
    # 1er passage : flag absent -> TypeError sur `flag + "!"`, checkpoint
    first = _run_script(tmp_path, SCRIPT_GUARD)
    assert first.returncode == 1
    assert "STOPPED at" in first.stdout
    assert "END_REACHED" not in first.stdout

    # 2e passage avec le flag : reprise à la ligne fautive, qui passe,
    # puis redémarrage à froid complet -> le script va jusqu'au bout
    second = _run_script(tmp_path, SCRIPT_GUARD, extra_env={FILE_FLAG: "go"})
    assert second.returncode == 0
    assert "resumed" in second.stdout
    assert "END_REACHED go" in second.stdout


def test_scan_sans_fonction_rejette_les_arguments():
    with pytest.raises(TypeError):
        scan(42)  # un entier n'est pas None ni une fonction
