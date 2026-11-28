import type { Boite } from '@/lib/types';

export interface BoiteAffichee { boite: Boite; libelle?: string; genre?: 'repere' | 'reponse' | 'faible' }

/**
 * Rectangles posés sur une coupe carrée (celle que l'IA a lue). Coordonnées en millièmes : un pourcentage CSS
 * suffit, quelle que soit la taille d'affichage. À placer dans un parent `position: relative` de même taille
 * que l'image.
 */
export function Boites({ boites, etiquettes = true }: { boites: BoiteAffichee[]; etiquettes?: boolean }) {
  return (
    <div className="boites" aria-hidden="true">
      {boites.map((b, i) => {
        const [x0, y0, x1, y1] = b.boite;
        return (
          <div
            key={i}
            className={`boite boite-${b.genre ?? 'repere'}`}
            style={{ left: `${x0 / 10}%`, top: `${y0 / 10}%`, width: `${(x1 - x0) / 10}%`, height: `${(y1 - y0) / 10}%` }}
          >
            {etiquettes && b.libelle && <span className={y0 < 70 ? 'dessous' : undefined}>{b.libelle}</span>}
          </div>
        );
      })}
    </div>
  );
}
