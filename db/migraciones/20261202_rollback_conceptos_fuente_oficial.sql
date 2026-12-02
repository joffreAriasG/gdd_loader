/* ============================================================================
   ROLLBACK de 20261202_conceptos_fuente_oficial.sql (GDD-09)
   Base: DGODELIVERY   Fecha: 2026-12-02

   Quita las dos tablas nuevas: gdd.atributo_fuente_oficial_concepto
   (con sus FK e indices) y staging.metadata_tecnica_concepto.

   CAMBIO DESTRUCTIVO: se pierden los vinculos fuente oficial <-> concepto
   cargados despues del despliegue. Por eso, antes de quitar la tabla, se
   copian a gdd.atributo_fuente_oficial_concepto_rollback (todas las filas,
   activas e historicas, con fecha_rollback; si ya existe por un rollback
   anterior, se agregan). Ese respaldo NO se borra. staging no se respalda
   (se regenera con la siguiente carga).

   El valor 'Concepto' de gdd.cat_clasificacion_investigacion SE CONSERVA:
   las filas de gdd.investigacion que lo usan lo necesitan (FK) y no afecta
   a gdd_loader 0.17.x. El respaldo gdd.cat_clasificacion_investigacion_bkp_20261202
   tampoco se borra.

   Antes de correrlo: volver gdd_loader a 0.17.x (0.18.0 escribe en estas
   tablas y fallaria sin ellas).

   Idempotente; una transaccion (todo o nada). SQL Server 2008 o superior.
   ========================================================================== */
SET NOCOUNT ON;
SET XACT_ABORT ON;
GO

BEGIN TRY
    BEGIN TRANSACTION;

    -- 1. Respaldo de los vinculos. Si el respaldo ya existe (un rollback
    --    anterior), se AGREGAN las filas: nunca se pierde un vinculo.
    --    CAST(id) evita copiar la propiedad IDENTITY, para poder agregar.
    IF OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') IS NOT NULL
    BEGIN
        IF OBJECT_ID('gdd.atributo_fuente_oficial_concepto_rollback', 'U') IS NULL
            EXEC(N'SELECT CAST(c.id AS bigint) AS id, c.id_fuente_oficial, c.id_investigacion,
                          c.activo, c.fecha_baja, c.fecha_carga, GETDATE() AS fecha_rollback
                   INTO gdd.atributo_fuente_oficial_concepto_rollback
                   FROM gdd.atributo_fuente_oficial_concepto c;');
        ELSE
            EXEC(N'INSERT INTO gdd.atributo_fuente_oficial_concepto_rollback
                       (id, id_fuente_oficial, id_investigacion, activo, fecha_baja, fecha_carga, fecha_rollback)
                   SELECT c.id, c.id_fuente_oficial, c.id_investigacion,
                          c.activo, c.fecha_baja, c.fecha_carga, GETDATE()
                   FROM gdd.atributo_fuente_oficial_concepto c;');
        PRINT 'Vinculos respaldados en gdd.atributo_fuente_oficial_concepto_rollback.';
    END

    -- 2. Tablas nuevas (las FK e indices se van con la tabla)
    IF OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') IS NOT NULL
        EXEC(N'DROP TABLE gdd.atributo_fuente_oficial_concepto;');
    IF OBJECT_ID('staging.metadata_tecnica_concepto', 'U') IS NOT NULL
        EXEC(N'DROP TABLE staging.metadata_tecnica_concepto;');

    -- 3. Verificacion antes del COMMIT
    IF OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') IS NOT NULL
       OR OBJECT_ID('staging.metadata_tecnica_concepto', 'U') IS NOT NULL
        RAISERROR('El rollback no quito todos los objetos.', 16, 1);

    COMMIT TRANSACTION;
    PRINT 'OK: rollback de conceptos por fuente oficial aplicado (''Concepto'' se conserva en el catalogo).';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
    DECLARE @err nvarchar(2048);
    SET @err = N'Se revirtio el rollback (no quedo nada a medias): ' + ERROR_MESSAGE();
    RAISERROR(@err, 16, 1);
END CATCH
GO
