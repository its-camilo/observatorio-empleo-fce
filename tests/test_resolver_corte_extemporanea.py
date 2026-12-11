from observatorio.normas_corrida import resolver_corte_corrida


def test_extemporanea_apunta_a_final_legacy():
    corte, ext = resolver_corte_corrida("extemporanea")
    assert corte == "Final"
    assert ext is True


def test_flag_extemporanea_con_corte_final():
    corte, ext = resolver_corte_corrida("final", extemporanea=True)
    assert corte == "Final"
    assert ext is True


def test_corrida_normal():
    corte, ext = resolver_corte_corrida("mitad")
    assert corte == "Mitad"
    assert ext is False