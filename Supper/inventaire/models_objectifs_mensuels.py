# inventaire/models_objectifs_mensuels.py
# OBJECTIFS MENSUELS de recettes par poste de péage / station de pesage (ex. « Objectif décembre 2026 »).
# Ils complètent les objectifs annuels : l'état de suivi compare le réalisé (quittances > recettes saisies > 0)
# à l'objectif du mois, ou à la somme des objectifs mensuels d'une période.

from decimal import Decimal  # Montants exacts

from django.core.validators import MaxValueValidator, MinValueValidator  # Bornes de validation
from django.db import models  # Outils de modélisation Django
from django.utils.translation import gettext_lazy as _  # Textes traduisibles (FR/EN)


class ObjectifMensuel(models.Model):
    """Objectif de recettes d'un mois pour un poste de péage ou une station de pesage."""

    poste = models.ForeignKey(  # Poste de péage ou station de pesage (même table Poste, champ type)
        'accounts.Poste', on_delete=models.CASCADE, related_name='objectifs_mensuels', verbose_name=_("Poste / station"))
    annee = models.IntegerField(  # Année de l'objectif
        _("Année"), validators=[MinValueValidator(2020), MaxValueValidator(2099)])
    mois = models.IntegerField(  # Mois de l'objectif (1 à 12)
        _("Mois"), validators=[MinValueValidator(1), MaxValueValidator(12)])
    montant_objectif = models.DecimalField(  # Montant en FCFA
        max_digits=15, decimal_places=2, validators=[MinValueValidator(Decimal('0'))], verbose_name=_("Objectif du mois (FCFA)"))
    cree_par = models.ForeignKey(  # Dernier utilisateur ayant saisi / importé l'objectif
        'accounts.UtilisateurSUPPER', on_delete=models.SET_NULL, null=True, blank=True, related_name='objectifs_mensuels_saisis')
    date_modification = models.DateTimeField(auto_now=True)  # Horodatage de la dernière modification

    class Meta:
        verbose_name = _("Objectif mensuel")  # Nom au singulier
        verbose_name_plural = _("Objectifs mensuels")  # Nom au pluriel
        unique_together = [('poste', 'annee', 'mois')]  # Un seul objectif par poste et par mois
        ordering = ['annee', 'mois', 'poste__nom']  # Tri naturel

    def __str__(self):
        """Libellé lisible."""
        return f"{self.poste} {self.mois:02d}/{self.annee} : {self.montant_objectif}"
